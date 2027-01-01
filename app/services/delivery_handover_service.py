"""The two verified handovers -- shop to rider, rider to shopper -- and the
photo fallback when the shopper can't be reached.

A rider cannot complete pickup or delivery by pressing a button
(COURIER_INTENTS has neither). They complete it by typing the code the other
party holds. On a match the steps the rider may have skipped ("I've arrived",
"ready to verify") are walked server-side and the completing transition is
applied, all in one transaction with the order-side effects:

* pickup  -> picked_up, the package goes out_for_delivery, the shopper's
            drop-off code is issued and sent to them (in-app + push, no SMS);
* drop-off -> delivered, through the one package-completion path, so the
            shop's settlement and the rider's credit fire exactly once.

A wrong code is counted and committed before the refusal is returned, so
retrying cannot reset the count. The fifth wrong code locks that code until an
admin resets it.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.rate_limit import RateLimitRule, enforce_rate_limits_with_memory_fallback
from app.models import Courier, Delivery, DeliveryEvent, DeliveryStatus, Order, Store, User
from app.services import delivery_codes as codes
from app.services import trip_service as trips
from app.services.delivery_notifications import notify_user
from app.services.delivery_state_machine import apply_transition, can_apply
from app.services.notification_audience import DELIVERY_CODE

logger = logging.getLogger(__name__)

S = DeliveryStatus


class HandoverCodeRejected(Exception):
    """A wrong (or locked) code. Rendered as 422 {detail, attempts_left, locked}."""

    def __init__(self, detail: str, attempts_left: int, locked: bool) -> None:
        super().__init__(detail)
        self.detail = detail
        self.attempts_left = attempts_left
        self.locked = locked

    def body(self) -> dict:
        return {"detail": self.detail, "attempts_left": self.attempts_left, "locked": self.locked}


def limit_verification(user: User, delivery_id: uuid.UUID) -> None:
    """Belt and braces on top of the five-try lock: a scripted client can't
    hammer the endpoint even across resets."""
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("delivery:verify:user", str(user.id), 20, 600),
            RateLimitRule("delivery:verify:delivery", f"{user.id}:{delivery_id}", 8, 60),
        ]
    )


def _walk(db: Session, delivery: Delivery, intents: list[str], user: User) -> None:
    for intent in intents:
        if can_apply(intent, delivery.status):
            apply_transition(db, delivery, intent, actor_type="courier", actor_user_id=user.id)


def _lock_held_delivery(db: Session, courier: Courier, delivery_id: uuid.UUID) -> tuple[Order, Delivery]:
    """Order first, then delivery -- the same order the shopper's
    confirm-received path takes, so the two can't deadlock. A trip locks every
    order and package on it."""
    held = db.scalar(
        select(Delivery.id).where(Delivery.id == delivery_id, Delivery.courier_id == courier.id)
    )
    job = trips.lock_job(db, delivery_id) if held else []
    if not job or job[0].courier_id != courier.id or job[0].order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Delivery not found.")
    return job[0].order, job[0]


def _refuse(db: Session, delivery: Delivery, which: str, failed: int, *, user: User) -> None:
    locked_now = failed >= codes.MAX_CODE_ATTEMPTS
    left = codes.attempts_left(failed)
    db.add(
        DeliveryEvent(
            delivery_id=delivery.id,
            event="code_mismatch",
            from_status=delivery.status,
            to_status=delivery.status,
            actor_type="courier",
            actor_user_id=user.id,
            context={"which": which, "attempts_left": left},
        )
    )
    if locked_now:
        codes.record_code_locked(db, delivery, which, actor_user_id=user.id)
    db.commit()
    if locked_now:
        holder = "the shop" if which == codes.PICKUP else "the customer"
        raise HandoverCodeRejected(
            f"That code was wrong 5 times, so it's locked. Ask ODOS support to reset it; {holder} "
            "will get a new one.",
            0,
            True,
        )
    raise HandoverCodeRejected(
        f"That code doesn't match. {left} {'try' if left == 1 else 'tries'} left.", left, False
    )


def _locked(which: str) -> HandoverCodeRejected:
    holder = "the shop" if which == codes.PICKUP else "the customer"
    return HandoverCodeRejected(
        f"This code is locked after too many wrong tries. Ask ODOS support to reset it; {holder} "
        "will get a new one.",
        0,
        True,
    )


# --------------------------------------------------------------------------
# Pickup
# --------------------------------------------------------------------------


def verify_pickup(db: Session, user: User, courier: Courier, delivery_id: uuid.UUID, code: str) -> Delivery:
    limit_verification(user, delivery_id)
    order, delivery = _lock_held_delivery(db, courier, delivery_id)

    if delivery.status not in codes.PICKUP_VERIFIABLE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The pickup code can only be checked while you're collecting this delivery.",
        )
    from app.services.delivery_dispatch_service import refuse_while_cancellation_is_open

    refuse_while_cancellation_is_open(order)
    if delivery.pickup_code_locked_at is not None:
        raise _locked(codes.PICKUP)
    expected = codes.unseal(delivery.pickup_code_cipher)
    if expected is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This delivery has no pickup code yet. Ask ODOS support to reset it.",
        )
    if not codes.codes_match(expected, code):
        delivery.pickup_code_failed_attempts = int(delivery.pickup_code_failed_attempts or 0) + 1
        if delivery.pickup_code_failed_attempts >= codes.MAX_CODE_ATTEMPTS:
            delivery.pickup_code_locked_at = datetime.now(UTC)
        _refuse(db, delivery, codes.PICKUP, delivery.pickup_code_failed_attempts, user=user)

    collected = trips.same_shop(db, delivery)
    for each in collected:
        _collect(db, each, user)
    # Each shopper gets their one code when the last of their packages is on the bike.
    waiting = {d.order_id for d in trips.uncollected(db, delivery)}
    for each in {d.order_id: d for d in collected if d.order_id not in waiting}.values():
        code = codes.door_code(db, [each])
        if code is not None:
            _send_dropoff_code(db, each.order, each, code, rider=user)
    db.commit()
    db.refresh(delivery)
    return delivery


def _collect(db: Session, delivery: Delivery, user: User) -> None:
    now = datetime.now(UTC)
    _walk(db, delivery, ["arrive_at_pickup", "begin_pickup_verification"], user)
    apply_transition(
        db, delivery, "complete_pickup", actor_type="courier", actor_user_id=user.id,
        context={"verified_by": "pickup_code"},
    )
    delivery.pickup_verified_at = now
    delivery.arrived_at_pickup_at = delivery.arrived_at_pickup_at or now
    # The code has done its job; nobody should be able to read it again.
    delivery.pickup_code_cipher = None
    order = delivery.order
    order.courier_picked_up_at = now

    from app.services.delivery_lifecycle_service import dispatch_package_with_courier
    from app.services.delivery_settlement_service import credit_waiting_time, package_for_delivery

    package = package_for_delivery(db, delivery)
    if package is not None:
        dispatch_package_with_courier(db, order, package, rider_user_id=user.id)
    credit_waiting_time(db, delivery)
    together = trips.same_door(db, delivery, trips.ON_BOARD)
    codes.start_dropoff_attempt(db, delivery, codes.door_code(db, together[1:]))
    db.flush()


def _send_dropoff_code(db: Session, order: Order, delivery: Delivery, code: str, *, rider: User | None, again: bool = False) -> None:
    """To the shopper only: in-app + push. No SMS in this stage."""
    shopper = order.user or db.get(User, order.user_id)
    if shopper is None:
        return
    first = ((rider.full_name or "").strip().split(" ")[0] if rider else "") or "Your rider"
    title = "New delivery code" if again else "Your order is on the way"
    lead = (
        f"Your delivery code for order #{order.order_number} has changed."
        if again
        else f"{first} has picked up order #{order.order_number}."
    )
    body = (
        f"{lead} Your delivery code is {code}. Give it to the rider when your order arrives. "
        "Don't share it before then."
    )
    try:
        from app.controllers.notification_controller import create_notification_event
        from app.services.push_service import dispatch_customer_order_push

        event = create_notification_event(
            db,
            shopper,
            kind=DELIVERY_CODE,
            title=title,
            body=body,
            icon="key-outline",
            accent="success",
            action_label="View order",
            route_type="order",
            route_target_id=str(order.id),
        )
        dispatch_customer_order_push(
            user=shopper, title=title, body=body, order=order, notification_event=event
        )
    except Exception:
        logger.exception("Could not send the drop-off code notice for order %s", order.order_number)


# --------------------------------------------------------------------------
# Drop-off
# --------------------------------------------------------------------------


def verify_dropoff(
    db: Session, user: User, courier: Courier, delivery_id: uuid.UUID, code: str
) -> tuple[Delivery, set[uuid.UUID]]:
    limit_verification(user, delivery_id)
    order, delivery = _lock_held_delivery(db, courier, delivery_id)

    if delivery.status not in codes.DROPOFF_VERIFIABLE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The delivery code can only be checked while you're delivering this order.",
        )
    attempt = codes.current_attempt(db, delivery)
    if attempt is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This delivery has no delivery code yet. Ask ODOS support to reset it.",
        )
    attempt = db.scalar(
        select(type(attempt)).where(type(attempt).id == attempt.id).with_for_update()
    )
    if attempt.code_locked_at is not None:
        raise _locked(codes.DROPOFF)
    expected = codes.unseal(attempt.dropoff_code_cipher)
    if expected is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This delivery code can't be read. Ask ODOS support to reset it.",
        )
    if not codes.codes_match(expected, code):
        attempt.code_failed_attempts = int(attempt.code_failed_attempts or 0) + 1
        # Counted over every attempt: going away and coming back brings a new
        # code, not five new guesses. Flushed, or this one would not count.
        db.flush()
        failed = codes.dropoff_failures(db, delivery)
        if failed >= codes.MAX_CODE_ATTEMPTS:
            for each in trips.same_door(db, delivery):
                if (open_attempt := codes.current_attempt(db, each)) is not None:
                    open_attempt.code_locked_at = datetime.now(UTC)
        _refuse(db, delivery, codes.DROPOFF, failed, user=user)

    together = trips.same_door(db, delivery, codes.DROPOFF_VERIFIABLE)
    changed: set[uuid.UUID] = set()
    for index, each in enumerate(together):
        changed |= _hand_over(db, each, user, last=index == len(together) - 1)
    from app.services.delivery_settlement_service import tell_rider_earned

    tell_rider_earned(db, together)
    if (trip := trips.trip_of(db, delivery)) is not None:
        trips.close_if_over(db, trip)
    db.commit()
    db.refresh(delivery)
    return delivery, changed


def _hand_over(db: Session, delivery: Delivery, user: User, *, last: bool) -> set[uuid.UUID]:
    from app.services.delivery_lifecycle_service import complete_package_by_courier_code
    from app.services.delivery_settlement_service import (
        credit_courier_for_delivery,
        mark_delivered,
        package_for_delivery,
    )

    now = datetime.now(UTC)
    attempt = codes.current_attempt(db, delivery)
    _walk(db, delivery, ["arrive_at_customer", "begin_delivery_verification"], user)
    apply_transition(
        db, delivery, "complete_delivery", actor_type="courier", actor_user_id=user.id,
        context={"verified_by": "dropoff_code", "attempt": attempt.attempt_number if attempt else None},
    )
    delivery.dropoff_verified_at = now
    delivery.arrived_at_customer_at = delivery.arrived_at_customer_at or now
    if attempt is not None:
        attempt.verified_at = now
        attempt.dropoff_code_cipher = None
    # Three packages at one door are one delivery on the rider's record.
    mark_delivered(db, delivery, counts=last)
    package = package_for_delivery(db, delivery)
    if package is not None:
        # Completes the package through the one completion path; that path
        # (on_package_completed) also credits the rider.
        return complete_package_by_courier_code(db, delivery.order, package, rider_user_id=user.id, tell=last)
    credit_courier_for_delivery(db, delivery)
    return set()


def record_dropoff_photo(
    db: Session, user: User, courier: Courier, delivery_id: uuid.UUID, photo_key: str,
    note: str | None = None,
) -> Delivery:
    """The shopper can't be reached: keep the photo as proof and move to
    customer_unavailable. Not delivered -- the shopper confirms receipt from
    their order page, or an admin resolves it."""
    order, delivery = _lock_held_delivery(db, courier, delivery_id)
    _walk(db, delivery, ["arrive_at_customer"], user)
    if not can_apply("report_customer_unavailable", delivery.status):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A drop-off photo can only be taken once you've arrived at the customer.",
        )
    if delivery.arrival_distance_m is None:
        from app.services.delivery_settlement_service import note_arrival

        note_arrival(delivery, courier)
    context = {"proof": "photo"}
    if note:
        context["note"] = note[:500]
    now = datetime.now(UTC)
    for each in trips.same_door(db, delivery, codes.DROPOFF_VERIFIABLE):
        _walk(db, each, ["arrive_at_customer"], user)
        apply_transition(
            db, each, "report_customer_unavailable", actor_type="courier",
            actor_user_id=user.id, context=context,
        )
        each.arrival_distance_m = delivery.arrival_distance_m
        each.dropoff_photo_key = photo_key
        each.dropoff_photo_at = now
        each.failure_reason = "customer_unavailable"
        each.failure_note = (note or "Photo taken at the address")[:500]
        each.attempt_count = (each.attempt_count or 0) + 1
        codes.end_dropoff_attempt(db, each, outcome="failed", reason="customer_unavailable")

    shopper = order.user or db.get(User, order.user_id)
    notify_user(
        db,
        shopper,
        kind="delivery_customer_unavailable",
        title="Your rider couldn't reach you",
        body=(
            f"The rider for order #{order.order_number} is at your address but couldn't reach you. "
            "They still have your package. Please check your phone, or call them from your order page."
        ),
        icon="camera-outline",
        accent="warning",
        action_label="View order",
        route_type="order",
        route_target_id=str(order.id),
    )
    db.commit()
    db.refresh(delivery)
    return delivery


# --------------------------------------------------------------------------
# Re-attempts and admin reset
# --------------------------------------------------------------------------


#: Visits to the customer before the package has to go back to the shop.
MAX_VISITS = 3


def refuse_another_attempt(db: Session, delivery: Delivery) -> None:
    if codes.dropoff_failures(db, delivery) >= codes.MAX_CODE_ATTEMPTS:
        raise _refusal("The delivery code is locked. Ask ODOS support to reset it before you try again.")
    if int(delivery.attempt_count or 0) >= MAX_VISITS:
        raise _refusal(f"You've tried {MAX_VISITS} times. Take the package back to the shop.")


def _refusal(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def start_new_attempt(db: Session, delivery: Delivery, *, rider: User | None) -> None:
    """A rider heading back out after the customer was unavailable gets a new
    attempt, and the shopper a new code -- the old one is dead."""
    order = delivery.order or db.get(Order, delivery.order_id)
    together = trips.same_door(db, delivery, trips.ON_BOARD)
    _, code = codes.start_dropoff_attempt(db, delivery)
    for each in together[1:]:
        codes.start_dropoff_attempt(db, each, code)
    if order is not None:
        _send_dropoff_code(db, order, delivery, code, rider=rider, again=True)


def reset_code(db: Session, admin: User, delivery_id: uuid.UUID, which: str) -> Delivery:
    delivery = db.scalar(select(Delivery).where(Delivery.id == delivery_id).with_for_update())
    if delivery is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Delivery not found.")
    order = delivery.order or db.get(Order, delivery.order_id)
    if which == codes.PICKUP:
        if delivery.status not in codes.PICKUP_CODE_VISIBLE or delivery.courier_id is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The pickup code can only be reset while a rider is collecting the delivery.",
            )
        code = codes.new_code()
        for each in trips.same_shop(db, delivery):
            codes.issue_pickup_code(each, code)
        store = db.get(Store, delivery.vendor_id) if delivery.vendor_id else None
        if store is not None and store.vendor_user_id and order is not None:
            notify_user(
                db,
                db.get(User, store.vendor_user_id),
                kind="vendor_order_update",
                title="New pickup code",
                body=(
                    f"ODOS support reset the pickup code for order #{order.order_number}. "
                    "Open the order to see the new code."
                ),
                accent="warning",
                action_label="View order",
                route_type="vendor_order",
                route_target_id=str(order.id),
            )
    elif which == codes.DROPOFF:
        if delivery.status not in codes.DROPOFF_CODE_VISIBLE:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The delivery code can only be reset while the rider is delivering.",
            )
        result = codes.reset_dropoff_code(db, delivery)
        if result is None:
            _, code = codes.start_dropoff_attempt(db, delivery)
        else:
            code = result[1]
        if order is not None:
            _send_dropoff_code(db, order, delivery, code, rider=None, again=True)
    else:  # pragma: no cover - the schema restricts it
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Unknown code.")

    db.add(
        DeliveryEvent(
            delivery_id=delivery.id,
            event="code_reset",
            from_status=delivery.status,
            to_status=delivery.status,
            actor_type="admin",
            actor_user_id=admin.id,
            context={"which": which},
        )
    )
    db.flush()
    return delivery
