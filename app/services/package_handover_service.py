"""The shopper's code when no rider on the app is involved.

* They collect it themselves: they get the code once it is packed, and read it
  out at the counter.
* The shop's own person brings it, without the rider app: they get the code when
  it is sent, and read it out at the door.

Either way the shop types it in and the package is delivered and paid at once,
instead of two days later. Without the code nothing changes: the shopper can
still confirm by hand, and a sent package still releases by itself.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Order, OrderPackage, User
from app.services import delivery_codes as codes
from app.services.delivery_notifications import notify_user
from app.services.notification_audience import DELIVERY_CODE
from app.services.order_state_service import HOLDS_MONEY

CONFIRMED_BY_CODE = "shop_code"
COLLECT = "collect"
#: A packed order nobody came for: one reminder.
NOT_COLLECTED = timedelta(days=2)


def is_waiting(order: Order, package: OrderPackage) -> bool:
    """The code is live: the package is packed to collect, or out with the shop's person."""
    if package.handover_code_cipher is None or package.vendor_status == "cancelled":
        return False
    if order.delivery_method == COLLECT:
        return package.vendor_status == "ready"
    return package.delivery_status == "out_for_delivery"


def code_for_shopper(order: Order, package: OrderPackage) -> str | None:
    if not is_waiting(order, package) or package.handover_failed_attempts >= codes.MAX_CODE_ATTEMPTS:
        return None
    return codes.unseal(package.handover_code_cipher)


def give_shopper_a_code(db: Session, order: Order, package: OrderPackage) -> None:
    code = codes.new_code()
    package.handover_code_cipher, package.handover_failed_attempts = codes.seal(code), 0
    shop = package.store_name or "the shop"
    collecting = order.delivery_method == COLLECT
    notify_user(
        db, order.user, kind=DELIVERY_CODE,
        title=f"Ready to collect at {shop}" if collecting else f"{shop} is on the way to you",
        body=(
            f"Order #{order.order_number} is packed. Your code is {code}. Say it at the counter when you have your items."
            if collecting
            else f"Your code for order #{order.order_number} is {code}. Say it only when you have your items."
        ),
        accent="success", action_label="View order", route_type="order", route_target_id=str(order.id),
    )


def new_code_for_shopper(db: Session, user: User, order_id: uuid.UUID, package_id: uuid.UUID) -> None:
    """After too many wrong tries. Only the shopper can ask, so a shop can't
    keep guessing."""
    from app.core.rate_limit import RateLimitRule, enforce_rate_limits_with_memory_fallback

    enforce_rate_limits_with_memory_fallback([RateLimitRule("shopper:new-code", str(user.id), 5, 3600)])
    row = db.execute(
        select(Order, OrderPackage).join(OrderPackage, OrderPackage.order_id == Order.id)
        .where(Order.id == order_id, OrderPackage.id == package_id, Order.user_id == user.id)
        .with_for_update()
    ).first()
    if row is None or not is_waiting(*row):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="This package isn't waiting for a code.")
    give_shopper_a_code(db, *row)
    db.commit()


def hand_over_with_code(db: Session, user: User, order_id: uuid.UUID, code: str) -> set[uuid.UUID]:
    """The shop types the shopper's code. Returns vendors whose wallet changed."""
    from app.core.rate_limit import RateLimitRule, enforce_rate_limits_with_memory_fallback
    from app.services.delivery_lifecycle_service import (
        _complete_package,
        _lock_order_by_id,
        _notify_customer_delivered,
        _package_note,
    )
    from app.services.order_fulfilment_service import order_awaits_cancellation_answer
    from app.services.order_package_service import package_for_vendor

    enforce_rate_limits_with_memory_fallback([RateLimitRule("shop:handover", str(user.id), 30, 600)])
    order = _lock_order_by_id(db, order_id)
    package = package_for_vendor(db, order, user.id) if order is not None else None
    if package is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found.")
    if package.delivery_status == "delivered":
        return set()
    if not is_waiting(order, package) or order.payment_status not in HOLDS_MONEY or order_awaits_cancellation_answer(order):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This order isn't waiting for a code.")
    if package.handover_failed_attempts >= codes.MAX_CODE_ATTEMPTS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Too many wrong codes. Ask the customer for a new code from their order page.",
        )
    if not codes.codes_match(codes.unseal(package.handover_code_cipher), code):
        package.handover_failed_attempts += 1
        left = codes.MAX_CODE_ATTEMPTS - package.handover_failed_attempts
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"That code doesn't match. {left} {'try' if left == 1 else 'tries'} left."
                if left
                else "Too many wrong codes. Ask the customer for a new code from their order page."
            ),
        )
    package.handover_code_cipher = None
    changed = _complete_package(
        db, order, package, confirmation_method=CONFIRMED_BY_CODE, actor_role="vendor", actor_id=user.id,
        note=_package_note(order, package, "handed over, customer's code confirmed"),
        event_type="SHOP_CODE_VERIFIED",
    )
    _notify_customer_delivered(
        db, order, title="You have your order",
        body=f"Order #{order.order_number} was handed to you. Thanks for shopping with ODOS.",
    )
    db.commit()
    return changed


def remind_uncollected(db: Session, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    for order, package in db.execute(
        select(Order, OrderPackage).join(OrderPackage, OrderPackage.order_id == Order.id).where(
            Order.delivery_method == COLLECT, Order.payment_status.in_(HOLDS_MONEY),
            OrderPackage.vendor_status == "ready", OrderPackage.ready_at < now - NOT_COLLECTED,
            OrderPackage.late_reminded_at.is_(None),
        )
    ).all():
        package.late_reminded_at = now
        notify_user(
            db, order.user, kind="order_status_update", title="Your order is waiting for you",
            body=f"{package.store_name or 'The shop'} still has order #{order.order_number}. Collect it when you can.",
            accent="neutral", action_label="View order", route_type="order", route_target_id=str(order.id),
        )
