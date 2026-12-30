"""A package coming back to the shop, and the shop saying it has it.

The rider ends the run by declaring the delivery failed; that alone makes the
return due (send_back). They carry it back, and the return is finished by the
person who receives it: the shop, or ODOS support for them. Never the rider.

A confirmed return puts the package in the same "to go out again" state as a
rescheduled one, with its auto-release clock stopped: it is on the shop's
shelf, so it must not mark itself delivered. Whether it is sent out again or
refunded is decided by people, not here.
"""

from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Delivery, DeliveryStatus, Order, User
from app.services import trip_service as trips
from app.services.delivery_notifications import (
    tell_rider_return_confirmed,
    tell_shopper_back_at_shop,
    tell_vendor_coming_back,
)
from app.services.delivery_state_machine import apply_transition, can_apply

S = DeliveryStatus

#: Where a return can be confirmed from. The earlier two cover a rider who
#: reached the shop without tapping "Start return", and deliveries that failed
#: before failing led to a return.
CONFIRMABLE = frozenset(
    {S.DELIVERY_FAILED.value, S.RETURN_REQUIRED.value, S.RETURNING_TO_VENDOR.value}
)


def send_back(db: Session, delivery: Delivery) -> None:
    """The delivery failed with the package in the rider's hands."""
    apply_transition(
        db, delivery, "require_return", actor_type="system",
        context={"reason": delivery.failure_reason} if delivery.failure_reason else None,
    )
    from app.services.delivery_settlement_service import package_for_delivery
    from app.services.order_package_service import order_tracking_eta

    # Nobody can have received it, so the clock that pays the shop stops here.
    package = package_for_delivery(db, delivery)
    if package is not None:
        package.auto_release_at = None
        package.tracking_eta = "Going back to the shop"
        if (order := db.get(Order, delivery.order_id)) is not None:
            order.tracking_eta = order_tracking_eta(order)
    tell_vendor_coming_back(db, delivery)


def confirm_return(db: Session, delivery_id, *, actor: User, actor_type: str, note: str | None = None) -> Delivery:
    """Finish the return. Repeating it after a lost reply changes nothing.
    The caller commits."""
    # Order first, then delivery: the lock order every other path takes.
    from app.services.delivery_lifecycle_service import _lock_order_by_id

    order = _lock_order_by_id(db, db.scalar(select(Delivery.order_id).where(Delivery.id == delivery_id)))
    delivery = db.scalar(
        select(Delivery)
        .where(Delivery.id == delivery_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None or delivery is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Delivery not found.")
    if delivery.status == S.RETURNED.value:
        return delivery
    if delivery.status not in CONFIRMABLE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="There is no package on its way back for this order.",
        )

    for intent in ("require_return", "start_return", "complete_return"):
        if can_apply(intent, delivery.status):
            apply_transition(
                db, delivery, intent, actor_type=actor_type, actor_user_id=actor.id,
                context={"note": note} if note and intent == "complete_return" else None,
            )
    if order.courier_id == delivery.courier_id:
        order.courier_id = None
        order.courier_assigned_at = None
        order.courier_picked_up_at = None
    _back_on_the_shelf(db, order, delivery, actor=actor, actor_type=actor_type)
    from app.services.delivery_settlement_service import credit_courier_for_failed_trip

    credit = credit_courier_for_failed_trip(db, delivery)
    tell_rider_return_confirmed(db, delivery, earned=credit.amount if credit else None)
    if (trip := trips.trip_of(db, delivery)) is not None:
        # The last package of the trip may be the one that came back.
        trips.close_if_over(db, trip)
    db.flush()
    return delivery


def _back_on_the_shelf(db: Session, order: Order, delivery: Delivery, *, actor: User, actor_type: str) -> None:
    from app.services.delivery_lifecycle_service import (
        CUSTOMER_PROBLEM,
        OUT_FOR_DELIVERY,
        RESCHEDULED,
        _package_note,
        _record_event,
    )
    from app.services.delivery_settlement_service import package_for_delivery
    from app.services.order_package_service import order_tracking_eta, recompute_order_rollup

    package = package_for_delivery(db, delivery)
    # Finished or cancelled some other way: that decision stands. A problem the
    # shopper reported is answered by the package being back.
    if (
        package is None
        or package.vendor_status == "cancelled"
        or package.delivery_status not in (OUT_FOR_DELIVERY, CUSTOMER_PROBLEM)
    ):
        return
    # From here it goes out again by itself: nothing gathers the others for a second
    # trip, so a shop still in the group could neither send it nor ask for a rider.
    trips.on_its_own(order, package)
    package.delivery_status = RESCHEDULED
    package.auto_release_at = None
    package.tracking_eta = None
    recompute_order_rollup(order)
    order.tracking_eta = order_tracking_eta(order)
    _record_event(
        db,
        order,
        status_value=RESCHEDULED,
        actor_role=actor_type,
        actor_id=actor.id,
        note=_package_note(order, package, "returned to the shop"),
        event_type="COURIER_RETURNED",
        extra_metadata={"package_id": str(package.id), "package_number": package.package_number},
    )
    tell_shopper_back_at_shop(db, delivery)


def vendor_return_delivery(db: Session, vendor: User, order_id) -> Delivery:
    """The return this shop may confirm on this order, or 404. The latest one
    if the order has been carried more than once."""
    from app.services.delivery_views import latest_delivery_for_vendor

    delivery = latest_delivery_for_vendor(db, vendor, order_id)
    if delivery is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found for this vendor."
        )
    return delivery
