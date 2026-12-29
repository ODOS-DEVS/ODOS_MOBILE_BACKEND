"""A shop choosing who carries its order.

Two kinds of rider, two different powers. A shop's own rider works for it, so it
hands them the order outright. An ODOS rider is asked: the order goes to that one
rider first, and to the riders nearest the shop if they don't take it.

The shop sees how long each ODOS rider would need to reach it, never where they
are.
"""

from __future__ import annotations

import uuid

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import ACTIVE_STATUSES, Courier, Delivery, Order, OrderPackage, Store, User
from app.models.courier import COURIER_ACTIVE
from app.services import rider_matching as matching
from app.services.delivery_dispatch_service import (
    active_delivery_for_order,
    create_delivery_for_package,
    open_offer,
    refuse_if_odos_collects_it_anyway,
    refuse_while_cancellation_is_open,
)
from app.services.trip_service import travels_together

#: ODOS riders shown to a shop, and how far away they may be by road.
ODOS_RIDERS_SHOWN = 5
ODOS_RIDERS_WITHIN_KM = 10.0


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _own_order(db: Session, user: User, order_id) -> tuple[Order, OrderPackage, Store]:
    from app.controllers.vendor_fleet_controller import _require_store
    from app.services.delivery_lifecycle_service import _lock_order_by_id
    from app.services.order_package_service import ensure_packages, package_for_vendor

    store = _require_store(db, user)
    order = _lock_order_by_id(db, order_id)
    package = None
    if order is not None:
        ensure_packages(db, order)
        package = package_for_vendor(db, order, user.id)
    if order is None or package is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found for this vendor."
        )
    return order, package, store


def _waiting_at_shop(package: OrderPackage) -> bool:
    """Packed and on the shelf, for the first time or back from a failed trip."""
    return package.vendor_status == "ready" or package.delivery_status == "rescheduled"


def _first_and_initial(name: str | None) -> str:
    parts = (name or "").split()
    return " ".join([parts[0], *(f"{p[0]}." for p in parts[1:2])]) if parts else "Rider"


def rider_options(db: Session, user: User, order_id) -> dict:
    """Who this shop could give the order to, best first."""
    order, package, store = _own_order(db, user, order_id)
    delivery = active_delivery_for_order(db, order.id, store_id=store.id)
    # Only read from, never saved: the order may have no delivery yet.
    trip = delivery or Delivery(
        order_id=order.id, vendor_id=store.id, pickup_latitude=store.latitude, pickup_longitude=store.longitude
    )
    free = {c.courier.id: c for c in matching.candidates(db, trip, vendor_scope=store.id)}
    busy = set(
        db.scalars(
            select(Delivery.courier_id).where(
                Delivery.courier_id.is_not(None), Delivery.status.in_(ACTIVE_STATUSES)
            )
        )
    )
    own = []
    for courier, rider in db.execute(
        select(Courier, User)
        .join(User, User.id == Courier.user_id)
        .where(Courier.vendor_id == store.id, Courier.status == COURIER_ACTIVE)
        .order_by(User.full_name.asc())
    ).all():
        found = free.get(courier.id)
        own.append(
            {
                "courier_id": courier.id,
                "name": rider.full_name or "Rider",
                "vehicle_type": matching.vehicle_name(courier),
                "minutes_away": found.minutes if found else None,
                "rating": courier.rating,
                "total_deliveries": courier.total_deliveries or 0,
                "state": "busy" if courier.id in busy else "online" if courier.is_online else "offline",
            }
        )
    nearest_first = {"online": 0, "busy": 1, "offline": 2}
    own.sort(key=lambda r: (nearest_first[r["state"]], r["minutes_away"] or 999, r["name"]))

    odos = []
    if settings.courier_dispatch_enabled:
        odos = [
            {
                "courier_id": c.courier.id,
                "name": _first_and_initial(c.user.full_name),
                "vehicle_type": matching.vehicle_name(c.courier),
                "minutes_away": c.minutes,
                "rating": c.courier.rating,
                "total_deliveries": c.courier.total_deliveries or 0,
                "state": "online",
            }
            for c in matching.candidates(db, trip)
            if c.minutes is not None and c.distance_km <= ODOS_RIDERS_WITHIN_KM and c.suited and not c.declined
        ][:ODOS_RIDERS_SHOWN]
    return {
        "can_choose": _waiting_at_shop(package) and not travels_together(order, package) and (delivery is None or delivery.courier_id is None),
        "own": own,
        "odos": odos,
    }


def choose_rider(db: Session, user: User, order_id, courier_id: uuid.UUID) -> dict:
    """Give the order to one of the shop's own riders, or ask one ODOS rider."""
    if not settings.courier_dispatch_enabled:
        raise _conflict("Riders on the ODOS app aren't available yet. Send this order out yourself.")
    order, package, store = _own_order(db, user, order_id)
    if not _waiting_at_shop(package):
        raise _conflict("Mark this order as ready first, then choose a rider.")
    refuse_while_cancellation_is_open(order)
    refuse_if_odos_collects_it_anyway(order, package)

    courier = db.get(Courier, courier_id)
    if courier is None or courier.vendor_id not in (None, store.id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rider not found.")
    delivery = active_delivery_for_order(db, order.id, store_id=store.id)
    if delivery is not None and delivery.courier_id is not None:
        raise _conflict("A rider already has this order. Ask for another rider first.")

    if courier.vendor_id == store.id:
        from app.services.delivery_admin_actions import assign_delivery

        if delivery is None:
            delivery = create_delivery_for_package(db, order, package, actor=user)
        delivery = assign_delivery(db, user, delivery.id, courier.id, None, actor_type="vendor")
        result = "assigned"
    else:
        delivery = delivery or create_delivery_for_package(db, order, package, actor=user)
        able = {c.courier.id for c in matching.candidates(db, delivery) if not c.declined}
        if courier.id not in able:
            raise _conflict("That rider just became unavailable. Choose another one.")
        open_offer(db, delivery, actor=user, actor_type="vendor", ask=courier)
        result = "asked"
    db.commit()
    return {"delivery_id": delivery.id, "status": delivery.status, "result": result}


def change_rider(db: Session, user: User, order_id, reason: str) -> dict:
    """Take the order off a rider who hasn't collected it, and find another."""
    from app.services.delivery_admin_actions import unassign_delivery

    order, _package, store = _own_order(db, user, order_id)
    delivery = active_delivery_for_order(db, order.id, store_id=store.id)
    if delivery is None:
        raise _conflict("No rider has this order.")
    if delivery.trip_id is not None:
        # The rider also carries other shops' packages; only ODOS may take them off it.
        raise _conflict("This rider is collecting from other shops too. Contact ODOS support to change them.")
    delivery = unassign_delivery(db, user, delivery.id, reason, actor_type="vendor")
    db.commit()
    return {"delivery_id": delivery.id, "status": delivery.status, "result": "asked"}
