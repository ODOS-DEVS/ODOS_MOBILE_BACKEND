"""Deliveries that have quietly stopped moving.

* An ODOS rider accepted and hasn't reached the shop: warn them, then give the
  order to someone else.
* A package has been with a rider far longer than any trip takes: tell ODOS,
  once. No money moves on its own while an ODOS rider still has the package, so
  somebody has to look.
* A rider went offline: forget where they were.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    ACTIVE_STATUSES,
    Courier,
    CourierWalletTransaction,
    Delivery,
    DeliveryEvent,
    DeliveryStatus,
    DeliveryTrip,
    User,
)
from app.services import trip_service as trips
from app.services.delivery_notifications import notify_user
from app.services.delivery_tracking_service import live_position
from app.services.delivery_zone_service import haversine_km
from app.services.rider_help_service import report_silent_riders

logger = logging.getLogger(__name__)
S = DeliveryStatus

_GOING_TO_SHOP = (S.ACCEPTED.value, S.EN_ROUTE_TO_PICKUP.value)
_GOING_TO_CUSTOMER = (
    S.PICKED_UP.value, S.EN_ROUTE_TO_CUSTOMER.value, S.ARRIVED_AT_CUSTOMER.value,
    S.DELIVERY_VERIFICATION.value, S.CUSTOMER_UNAVAILABLE.value,
)
_COMING_BACK = (S.DELIVERY_FAILED.value, S.RETURN_REQUIRED.value, S.RETURNING_TO_VENDOR.value)

#: (statuses, hours since collecting, event that marks it as told, what is wrong)
_OVERDUE = (
    (_GOING_TO_CUSTOMER, 3, "overdue_delivery", "has had this package for over 3 hours without delivering it"),
    (_COMING_BACK, 24, "overdue_return", "still hasn't brought this package back to the shop"),
)
#: Close enough to the shop that taking the order away would waste the trip.
_NEARLY_THERE_KM = 1.0
#: The last door of a day run is a long way from its first shop.
DAY_RUN_LONGEST = timedelta(hours=9)


def _on_day_runs():
    return (
        select(Delivery.id).join(DeliveryTrip, DeliveryTrip.id == Delivery.trip_id).where(DeliveryTrip.kind == "day")
    )


def watch_deliveries(db: Session, *, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    steps = (_chase_late_pickups, _report_overdue, _settle_called_off, report_silent_riders, _forget_offline_positions)
    for step in steps:
        try:
            step(db, now)
            db.commit()
        except Exception:
            db.rollback()
            logger.exception("Delivery watch step %s failed", step.__name__)


def _chase_late_pickups(db: Session, now: datetime) -> None:
    from app.services.delivery_admin_actions import unassign_delivery

    warn_after = timedelta(minutes=settings.late_pickup_warn_minutes)
    release_after = timedelta(minutes=settings.late_pickup_release_minutes)
    late = db.execute(
        select(Delivery.id, Delivery.late_pickup_warned_at, Delivery.accepted_at).where(
            Delivery.status.in_(_GOING_TO_SHOP), Delivery.fleet == "odos", Delivery.accepted_at < now - warn_after,
            # A day run collects over two hours, in the order the rider chooses.
            Delivery.id.not_in(_on_day_runs()),
        )
    ).all()
    for delivery_id, warned_at, accepted_at in late:
        delivery = db.get(Delivery, delivery_id)
        courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
        if courier is None or any(d.arrived_at_pickup_at for d in trips.job_of(db, delivery)):
            continue  # already collecting: the other shops on the trip come next
        if warned_at is None or warned_at < accepted_at:
            delivery.late_pickup_warned_at = now
            notify_user(
                db, db.get(User, courier.user_id), kind="courier_late_pickup", title="Are you on your way?",
                body=(
                    f"{delivery.pickup_name or 'The shop'} is waiting for you. If you can't collect it, hand "
                    "the delivery back, or it goes to another rider soon."
                ),
                accent="warning", route_type="courier_delivery", route_target_id=str(delivery.id),
            )
        elif accepted_at < now - release_after and not _nearly_there(delivery, courier):
            unassign_delivery(db, None, delivery.id, "not collected in time", actor_type="system")
        db.commit()


def _settle_called_off(db: Session, now: datetime) -> None:
    """Cancelled after a rider had agreed to it. On a longer trip they keep the
    pay (it moves to what remains); standing in the shop with nothing else, they
    get part of it. Cancelling an order runs inside a flush, so it is done here."""
    from app.services.delivery_settlement_service import KIND_WASTED, credit_wasted_trip

    paid = select(CourierWalletTransaction.delivery_id).where(CourierWalletTransaction.kind == KIND_WASTED)
    for delivery in db.scalars(
        select(Delivery).where(
            Delivery.status == S.CANCELLED.value, Delivery.courier_id.is_not(None),
            Delivery.cancelled_at > now - timedelta(days=1), Delivery.id.not_in(paid),
            (Delivery.trip_id.is_not(None)) | (Delivery.pickup_distance_m.is_not(None)),
        )
    ).all():
        going_on = delivery.trip_id is not None and any(
            d.status in ACTIVE_STATUSES for d in trips.members(db, trips.trip_of(db, delivery))
        )
        trips.leave_trip(db, delivery)
        if not going_on:
            credit_wasted_trip(db, delivery)


def _nearly_there(delivery: Delivery, courier: Courier) -> bool:
    here = live_position(delivery, courier)
    if here is None or delivery.pickup_latitude is None or delivery.pickup_longitude is None:
        return False
    return haversine_km(*here, delivery.pickup_latitude, delivery.pickup_longitude) <= _NEARLY_THERE_KM


def _report_overdue(db: Session, now: datetime) -> None:
    from app.services.delivery_ops_monitor_service import _admin_users

    for statuses, hours, event, problem in _OVERDUE:
        told = select(DeliveryEvent.delivery_id).where(DeliveryEvent.event == event)
        for delivery in db.scalars(
            select(Delivery).where(
                Delivery.status.in_(statuses),
                Delivery.fleet == "odos",
                Delivery.picked_up_at < now - timedelta(hours=hours),
                (Delivery.id.not_in(_on_day_runs())) | (Delivery.picked_up_at < now - DAY_RUN_LONGEST),
                Delivery.id.not_in(told),
            )
        ).all():
            courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
            rider = db.get(User, courier.user_id) if courier else None
            db.add(
                DeliveryEvent(
                    delivery_id=delivery.id, event=event, from_status=delivery.status,
                    to_status=delivery.status, actor_type="system",
                )
            )
            for admin in _admin_users(db):
                notify_user(
                    db, admin, kind="delivery_overdue", title="A package may be missing",
                    body=(
                        f"{(rider.full_name if rider else None) or 'A rider'} {problem} "
                        f"(order #{delivery.order.order_number}). Call them."
                    ),
                    accent="warning", action_label="Open delivery", route_type="order",
                    route_target_id=str(delivery.order_id),
                )


def _forget_offline_positions(db: Session, _now: datetime) -> None:
    at_work = select(Delivery.courier_id).where(
        Delivery.courier_id.is_not(None), Delivery.status.in_(ACTIVE_STATUSES)
    )
    db.execute(
        update(Courier)
        .where(
            Courier.is_online.is_(False), Courier.current_latitude.is_not(None), Courier.id.not_in(at_work)
        )
        .values(
            current_latitude=None, current_longitude=None, current_heading=None, current_speed=None,
            location_accuracy=None, location_updated_at=None,
        )
        .execution_options(synchronize_session=False)
    )


def process_delivery_watch() -> None:
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        watch_deliveries(db)
    finally:
        db.close()
