"""Two decisions about a trip that only a person at ODOS can make: the package
is gone, and whether a failed trip nobody could verify gets paid.

Neither commits; the caller does, with the audit entry.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models import Courier, Delivery, User
from app.services import trip_service
from app.services.delivery_notifications import notify_user
from app.services.delivery_settlement_service import (
    FLEET_ODOS,
    REVIEW_PAID,
    REVIEW_PENDING,
    REVIEW_REFUSED,
    credit_courier_for_failed_trip,
    package_for_delivery,
)
from app.services.delivery_state_machine import apply_transition


def _not_your_own(db: Session, admin: User, delivery: Delivery) -> None:
    courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
    if courier is not None and courier.user_id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="You can't decide about your own delivery."
        )


def report_lost(
    db: Session, admin: User, delivery_id: uuid.UUID, reason: str, *, suspend: bool, pay_shop: bool = True
) -> Delivery:
    """The rider has the package and it isn't coming back. The shopper gets all
    their money back, nothing returns to the shelf and the rider isn't paid.

    The shop did its part when the rider's code was checked at the counter, so
    when the rider was ODOS's, ODOS pays the shop what the sale would have earned
    it. `pay_shop=False` is for a loss that looks arranged: nothing is paid until
    ODOS has spoken to the shop. A shop's own rider is the shop's to sort out."""
    from app.controllers.order_cancellation_controller import settle_cancelled_package
    from app.controllers.wallet_controller import compensate_lost_package
    from app.services.delivery_admin_actions import _lock_delivery, suspend_courier
    from app.services.delivery_codes import end_dropoff_attempt
    from app.services.order_package_service import order_tracking_eta, recompute_order_rollup
    from app.services.order_state_service import refund_is_owed

    delivery = _lock_delivery(db, delivery_id)
    _not_your_own(db, admin, delivery)
    apply_transition(
        db, delivery, "report_lost", actor_type="admin", actor_user_id=admin.id, context={"reason": reason}
    )
    delivery.failure_reason, delivery.failure_note = "package_lost", reason[:500]
    # The code must not complete a delivery that was refunded.
    end_dropoff_attempt(db, delivery, outcome="failed", reason="package_lost")

    order, package = delivery.order, package_for_delivery(db, delivery)
    if order.courier_id == delivery.courier_id:
        order.courier_id = None
    if package is not None and package.vendor_status not in ("cancelled", "delivered"):
        before, package.vendor_status = package.vendor_status, "cancelled"
        package.cancelled_at = datetime.now(UTC)
        package.cancellation_reason = "Lost by the delivery rider"
        package.auto_release_at = package.tracking_eta = None
        was_paid = refund_is_owed(order)
        settle_cancelled_package(db, order, package, initiated_by=admin, previous_stage=before, lost=True)
        recompute_order_rollup(order)
        order.tracking_eta = order_tracking_eta(order)
        notify_user(
            db, db.get(User, order.user_id), kind="order_cancelled", title="Your package was lost",
            body=(
                f"We're sorry. Order #{order.order_number} was lost on the way to you. "
                "You'll get your money back, delivery included."
            ),
            accent="warning", action_label="View order", route_type="order", route_target_id=str(order.id),
        )
        repaid = (
            compensate_lost_package(db, order, package, delivery.id)
            if pay_shop and was_paid and package.vendor_user_id and delivery.fleet == FLEET_ODOS
            else 0.0
        )
        if repaid:
            what_now = f"ODOS has added GH₵{repaid:.2f} to your wallet, what the sale would have earned you."
        elif delivery.fleet == FLEET_ODOS:
            what_now = "ODOS will contact you about it."
        else:
            what_now = "The customer is being refunded. Speak to your rider about the package."
        notify_user(
            db, db.get(User, package.vendor_user_id), kind="vendor_order_update",
            title="A package was lost by the rider",
            body=f"Order #{order.order_number} was lost after the rider collected it. {what_now}",
            accent="warning", action_label="View order", route_type="vendor_order",
            route_target_id=str(order.id),
        )

    if (trip := trip_service.trip_of(db, delivery)) is not None:
        trip_service.close_if_over(db, trip)

    courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
    if courier is not None:
        notify_user(
            db, db.get(User, courier.user_id), kind="delivery_cancelled", title="A package was reported lost",
            body=(
                f"ODOS closed order #{order.order_number} as lost, so there's no pay for it. "
                "If you still have the package, call ODOS now."
            ),
            accent="warning", route_type="courier_delivery", route_target_id=str(delivery.id),
        )
    if suspend and courier is not None:
        suspend_courier(db, admin, courier, "A package you collected was reported lost")
    db.flush()
    return delivery


def decide_failed_trip_pay(db: Session, admin: User, delivery_id: uuid.UUID, *, pay: bool) -> Delivery:
    from app.services.delivery_admin_actions import _lock_delivery

    delivery = _lock_delivery(db, delivery_id)
    _not_your_own(db, admin, delivery)
    if delivery.failed_trip_review != REVIEW_PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="There is no trip pay waiting for a decision here."
        )
    delivery.failed_trip_review = REVIEW_PAID if pay else REVIEW_REFUSED
    credit = credit_courier_for_failed_trip(db, delivery) if pay else None
    courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
    if courier is not None:
        number = delivery.order.order_number
        notify_user(
            db, db.get(User, courier.user_id), kind="courier_earning",
            title="Your failed trip was checked",
            body=(
                f"GH₵{credit.amount:.2f} for order #{number} is in your ODOS wallet."
                if credit
                else f"The trip for order #{number} doesn't get paid. Contact ODOS support if you disagree."
            ),
            accent="success" if credit else "neutral", route_type="courier_earnings",
            route_target_id=str(delivery.id),
        )
    db.flush()
    return delivery
