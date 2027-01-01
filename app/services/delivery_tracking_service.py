"""Where a delivery is right now, for the shopper, the shop and the rider.

A rider's position is shown only while they hold an active delivery, and only
if it was recorded after they accepted it: never where they were before, never
where they went next. `live_position` is that rule, and everything that shows
a position goes through it. Handover codes are never read here.

Road routes come from routing_service, which can wait on another server. Each
endpoint therefore reads what it needs, ends its transaction, and only then
asks for a route.
"""

from __future__ import annotations

import math
import uuid
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core.ghana_regions import is_in_ghana
from app.models import ACTIVE_STATUSES, Courier, Delivery, DeliveryEvent, DeliveryStatus, Order, Store, User
from app.services import routing_service
from app.services.delivery_steps import public_step_label, shop_step_label
from app.services.delivery_zone_service import haversine_km

S = DeliveryStatus

STALE_AFTER = timedelta(minutes=2)
NEARBY_KM = 0.5
#: A position vaguer than this can't say the rider is within 500 m.
NEARBY_MAX_ACCURACY_M = 300.0

_TO_SHOP = frozenset({S.ACCEPTED.value, S.EN_ROUTE_TO_PICKUP.value})
_AT_SHOP = frozenset({S.ARRIVED_AT_PICKUP.value, S.PICKUP_VERIFICATION.value})
_TO_CUSTOMER = frozenset({S.PICKED_UP.value, S.EN_ROUTE_TO_CUSTOMER.value})
_AT_CUSTOMER = frozenset(
    {S.ARRIVED_AT_CUSTOMER.value, S.DELIVERY_VERIFICATION.value, S.CUSTOMER_UNAVAILABLE.value}
)
_GOING_BACK = frozenset({S.RETURN_REQUIRED.value, S.RETURNING_TO_VENDOR.value})
#: The rider is travelling, so there is a route and an arrival time to show.
_TRAVELLING = _TO_SHOP | _TO_CUSTOMER | _GOING_BACK


# --------------------------------------------------------------------------
# The rider's position
# --------------------------------------------------------------------------


def live_position(delivery: Delivery, courier: Courier | None) -> routing_service.Point | None:
    if (
        courier is None
        or delivery.courier_id != courier.id
        or delivery.status not in ACTIVE_STATUSES
        or delivery.accepted_at is None
        or courier.location_updated_at is None
        or courier.location_updated_at < delivery.accepted_at
        or courier.current_latitude is None
        or courier.current_longitude is None
        # A phone that has lost its way, or is made to lie, has no arrival time to give.
        or not is_in_ghana(courier.current_latitude, courier.current_longitude)
    ):
        return None
    return courier.current_latitude, courier.current_longitude


def shown_position(db: Session, delivery: Delivery, courier: Courier | None) -> routing_service.Point | None:
    """live_position for a shopper or shop. On a day run the rider is on their way
    to other people's homes, so each shopper sees them only on the last stretch."""
    from app.services.trip_service import trip_of

    trip = trip_of(db, delivery)
    if trip is not None and trip.kind == "day" and delivery.status == S.PICKED_UP.value:
        return None
    return live_position(delivery, courier)


def _pin(latitude: float | None, longitude: float | None) -> routing_service.Point | None:
    return None if latitude is None or longitude is None else (latitude, longitude)


def target_pin(delivery: Delivery) -> routing_service.Point | None:
    """Where the rider is heading: the shop until they have the package and
    again on a return, the customer in between."""
    if delivery.status in _TO_CUSTOMER | _AT_CUSTOMER:
        return _pin(delivery.dropoff_latitude, delivery.dropoff_longitude)
    if delivery.status in _TO_SHOP | _AT_SHOP | _GOING_BACK:
        return _pin(delivery.pickup_latitude, delivery.pickup_longitude)
    return None


def _vehicle(courier: Courier) -> str:
    return getattr(courier.vehicle_type, "value", courier.vehicle_type)


def record_location(db: Session, courier: Courier, payload) -> None:
    """Store a ping, unless a newer one is already stored, and tell the
    shopper the first time it puts the rider close to them."""
    now = datetime.now(UTC)
    recorded = payload.recorded_at or now
    if recorded.tzinfo is None:
        recorded = recorded.replace(tzinfo=UTC)
    # A phone clock running ahead must not make later pings look old.
    recorded = min(recorded, now)
    stored = db.execute(
        update(Courier)
        .where(
            Courier.id == courier.id,
            or_(Courier.location_updated_at.is_(None), Courier.location_updated_at <= recorded),
        )
        .values(
            current_latitude=payload.latitude,
            current_longitude=payload.longitude,
            current_heading=payload.heading,
            current_speed=payload.speed,
            location_accuracy=payload.accuracy,
            location_updated_at=recorded,
        )
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if stored.rowcount:
        db.refresh(courier)
        _tell_if_nearby(db, courier)


def _tell_if_nearby(db: Session, courier: Courier) -> None:
    if (courier.location_accuracy or 0) > NEARBY_MAX_ACCURACY_M:
        return
    from app.services.delivery_notifications import tell_shopper_nearby

    for delivery in db.scalars(
        select(Delivery).where(
            Delivery.courier_id == courier.id,
            Delivery.status.in_(_TO_CUSTOMER),
            Delivery.nearby_notified_at.is_(None),
        )
    ).all():
        here, there = live_position(delivery, courier), target_pin(delivery)
        if here is None or there is None or haversine_km(*here, *there) > NEARBY_KM:
            continue
        # Claimed in one statement, so two pings at once tell them once.
        claimed = db.execute(
            update(Delivery)
            .where(Delivery.id == delivery.id, Delivery.nearby_notified_at.is_(None))
            .values(nearby_notified_at=datetime.now(UTC))
            .execution_options(synchronize_session=False)
        )
        if claimed.rowcount:
            tell_shopper_nearby(db, delivery)
        db.commit()


# --------------------------------------------------------------------------
# Tracks
# --------------------------------------------------------------------------


def eta_minutes_without_calling(delivery: Delivery, courier: Courier | None) -> int | None:
    """Minutes until the rider reaches the customer, for the order page: the
    remembered route when there is one, so it agrees with the live map."""
    if delivery.status not in _TO_CUSTOMER:
        return None
    here, there = live_position(delivery, courier), target_pin(delivery)
    if here is None or there is None:
        return None
    route = routing_service.route_for_leg(
        delivery.id, here, there, vehicle_type=_vehicle(courier), fetch=False
    )
    return _eta(route, courier.location_updated_at, datetime.now(UTC))[0]


def _eta(route: dict, measured_at: datetime, now: datetime) -> tuple[int | None, datetime | None]:
    """Nothing once the position is stale: an old position has no honest
    arrival time."""
    if now - measured_at > STALE_AFTER:
        return None, None
    at = max(measured_at + timedelta(seconds=route["duration_s"]), now)
    return max(1, math.ceil((at - now).total_seconds() / 60)), at


#: DeliveryStatus order, for events written in one transaction (same time).
_RANK = {s.value: i for i, s in enumerate(DeliveryStatus)}


def _timeline(events: list[DeliveryEvent], label) -> list[dict]:
    """One entry per change a person would notice."""
    moves = [
        e for e in events
        if e.to_status and e.to_status != e.from_status and e.to_status != S.PENDING_ASSIGNMENT.value
    ]
    moves.sort(key=lambda e: (e.occurred_at, _RANK.get(e.to_status, 0)))
    entries: list[dict] = []
    for e in moves:
        text = label(e.to_status)
        if not entries or entries[-1]["label"] != text:
            entries.append({"status": e.to_status, "label": text, "at": e.occurred_at})
    return entries


def _read_track(db: Session, delivery: Delivery, package_id, label) -> dict:
    """Everything the database knows, as plain values."""
    from app.services.trip_service import stops_before

    courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
    rider = db.get(User, courier.user_id) if courier else None
    here = shown_position(db, delivery, courier)
    events = db.scalars(select(DeliveryEvent).where(DeliveryEvent.delivery_id == delivery.id)).all()
    return {
        "package_id": package_id,
        "delivery_id": delivery.id,
        "status": delivery.status,
        "step_label": label(delivery.status),
        "is_live": here is not None,
        "stops_before": stops_before(db, delivery),
        "rider": (
            {
                "first_name": (rider.full_name or "").strip().split(" ")[0] or None if rider else None,
                "vehicle_type": _vehicle(courier),
                "rating": courier.rating,
                "latitude": here[0] if here else None,
                "longitude": here[1] if here else None,
                "heading": courier.current_heading if here else None,
                "updated_at": courier.location_updated_at if here else None,
            }
            if courier
            else None
        ),
        "pickup": {
            "name": delivery.pickup_name,
            "latitude": delivery.pickup_latitude,
            "longitude": delivery.pickup_longitude,
        },
        "dropoff": {"latitude": delivery.dropoff_latitude, "longitude": delivery.dropoff_longitude},
        "timeline": _timeline(list(events), label),
        "_from": here,
        "_to": target_pin(delivery) if delivery.status in _TRAVELLING else None,
    }


def _finish_track(track: dict, now: datetime) -> dict:
    """Add what may need the routing server. No database from here on."""
    here, there = track.pop("_from"), track.pop("_to")
    rider = track["rider"]
    route, eta = None, (None, None)
    if here and there:
        found = routing_service.route_for_leg(
            track["delivery_id"], here, there, vehicle_type=rider["vehicle_type"]
        )
        eta = _eta(found, rider["updated_at"], now)
        route = {k: v for k, v in found.items() if k != "steps"}
    return {
        **track,
        "is_stale": bool(here) and now - rider["updated_at"] > STALE_AFTER,
        "route": route,
        "eta_minutes": eta[0],
        "eta_at": eta[1],
    }


def shopper_tracking(db: Session, user: User, order_id: uuid.UUID) -> dict:
    from app.services.delivery_views import deliveries_by_package

    order = db.scalar(select(Order).where(Order.id == order_id, Order.user_id == user.id))
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found.")
    tracks = [
        _read_track(db, delivery, package.id, public_step_label)
        for package, delivery in deliveries_by_package(db, order)
    ]
    db.commit()
    now = datetime.now(UTC)
    return {"order_id": order_id, "server_time": now, "packages": [_finish_track(t, now) for t in tracks]}


def vendor_tracking(db: Session, vendor: User, order_id: uuid.UUID) -> dict | None:
    """The delivery of this shop's own package. The caller has checked the
    account is an approved shop with items on the order."""
    from app.services.delivery_settlement_service import package_for_delivery
    from app.services.delivery_views import latest_delivery_for_vendor

    delivery = latest_delivery_for_vendor(db, vendor, order_id)
    if delivery is None:
        db.commit()
        return None
    package = package_for_delivery(db, delivery)
    track = _read_track(db, delivery, package.id if package else None, shop_step_label)
    db.commit()
    return _finish_track(track, datetime.now(UTC))


# --------------------------------------------------------------------------
# The rider's map
# --------------------------------------------------------------------------


def rider_route(db: Session, courier: Courier, delivery: Delivery, origin: routing_service.Point) -> dict:
    if delivery.status not in ACTIVE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This delivery is finished, so there is no route."
        )
    target = target_pin(delivery)
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This stop has no map pin. Use the written address.",
        )
    leg, vehicle = delivery.id, _vehicle(courier)
    db.commit()
    return routing_service.route_for_leg(leg, origin, target, vehicle_type=vehicle)


BUSY_DAYS = 14
#: Below these, "busy" would be a handful of orders dressed up as a pattern.
BUSY_MIN_DELIVERIES = 10
BUSY_MIN_PER_CELL = 3
_CELL_DEGREES = 0.009  # about 1 km


def busy_areas(db: Session, courier: Courier) -> list[dict]:
    """Where work has come from lately, by shop position only. A rider sees
    the work they could take: ODOS deliveries, or their own shop's."""
    query = (
        select(
            Delivery.pickup_latitude,
            Delivery.pickup_longitude,
            func.max(func.coalesce(Store.city, Store.region)),
            func.count(Delivery.id),
        )
        .outerjoin(Store, Store.id == Delivery.vendor_id)
        .where(
            Delivery.created_at >= datetime.now(UTC) - timedelta(days=BUSY_DAYS),
            Delivery.status != S.CANCELLED.value,
            Delivery.pickup_latitude.is_not(None),
            Delivery.pickup_longitude.is_not(None),
            Delivery.vendor_id == courier.vendor_id if courier.vendor_id else Delivery.fleet == "odos",
        )
        .group_by(Delivery.pickup_latitude, Delivery.pickup_longitude)
    )
    counts: dict[tuple[int, int], int] = defaultdict(int)
    names: dict[tuple[int, int], Counter] = defaultdict(Counter)
    for latitude, longitude, area, count in db.execute(query).all():
        if not (math.isfinite(latitude) and math.isfinite(longitude)):
            continue
        cell = (math.floor(latitude / _CELL_DEGREES), math.floor(longitude / _CELL_DEGREES))
        counts[cell] += count
        if area:
            names[cell][area] += count
    if sum(counts.values()) < BUSY_MIN_DELIVERIES:
        return []
    busiest = max(counts.values())
    return [
        {
            "latitude": round((cell[0] + 0.5) * _CELL_DEGREES, 5),
            "longitude": round((cell[1] + 0.5) * _CELL_DEGREES, 5),
            "level": 3 if count * 3 >= busiest * 2 else 2 if count * 3 >= busiest else 1,
            "label": names[cell].most_common(1)[0][0] if names[cell] else "Busy area",
        }
        for cell, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[:50]
        if count >= BUSY_MIN_PER_CELL
    ]
