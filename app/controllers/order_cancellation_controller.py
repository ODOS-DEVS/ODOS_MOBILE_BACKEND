"""Cancelling an order, and getting the money back.

Two processes, deliberately not one. Cancelling stops fulfilment; refunding
returns money. They happen at different moments, can fail independently, and
collapsing them is what produced orders whose payment was recorded as
"cancelled" — a word that answers neither question.

Nothing here decides policy on its own; `order_state_service` holds the rules
and this module carries them out inside transactions.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.controllers.notification_controller import create_notification_event
from app.models import Order, Product, User
from app.models.order_refund import OrderRefund
from app.schemas.order import AdminOrderRefundRead, OrderRefundRead
from app.services import order_state_service as st
from app.services.delivery_settlement_service import (
    CUSTOMER_SIDE_REASONS,
    returned_deliveries,
    returned_delivery,
)
from app.services.inventory_service import record_stock_change
from app.services.money_text import cedis
from app.services.negotiation_service import give_back_agreements
from app.services.order_timeline_service import record_order_status_event
from app.services.refund_service import (
    open_refund_for,
    quote_refund,
    refund_reference,
    refunded_total,
)

logger = logging.getLogger(__name__)

#: Structured reasons, so cancellations can be counted rather than only read.
CUSTOMER_REASONS = {
    "ordered_by_mistake",
    "found_better_price",
    "changed_my_mind",
    "wrong_product",
    "wrong_delivery_details",
    "taking_too_long",
    "duplicate_order",
    "other",
}
VENDOR_REASONS = {
    "out_of_stock", "product_unavailable", "listing_error", "cannot_fulfil", "buyer_requested", "other",
}
ADMIN_REASONS = {"payment_concern", "policy_violation", "vendor_issue", "customer_request", "system_error", "other"}


def _load(db: Session, order_id: str) -> Order:
    order = db.scalar(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.packages))
        .where(Order.id == order_id)
        .with_for_update()
    )
    if not order:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found.")
    return order


def _notify(db: Session, user_id, *, order: Order, kind: str, title: str, body: str, accent="neutral", to_shop=False):
    recipient = db.get(User, user_id) if user_id else None
    if not recipient:
        return
    try:
        create_notification_event(
            db,
            recipient,
            kind=kind,
            title=title,
            body=body,
            icon="close-circle-outline",
            accent=accent,
            action_label="View order",
            route_type="vendor_order" if to_shop else "order",
            route_target_id=str(order.id),
        )
    except Exception:
        logger.exception("Failed to record cancellation notification for %s", user_id)


def _has_open_payment_attempt(db: Session, order: Order) -> bool:
    """Is a payment for this order still with the provider?

    This is what separates "walked away from checkout" from "the mobile-money
    prompt is still on their phone". The first can be cancelled outright; the
    second must be held, because tearing the order away mid-payment either
    strands the money or hands over free goods.
    """
    from app.models.payment import PaymentTransaction

    return (
        db.scalar(
            select(PaymentTransaction.id).where(
                PaymentTransaction.order_id == order.id,
                PaymentTransaction.status == "pending",
            )
        )
        is not None
    )


def _sent_packages(db: Session, order: Order) -> list:
    """Packages that left their shop and aren't back on its shelf, delivered ones included."""
    return [
        package
        for package in (getattr(order, "packages", None) or [])
        if (package.vendor_status or "").strip().lower() in st.AFTER_DISPATCH
        and returned_delivery(db, order, package) is None
    ]


def _live_packages(order: Order) -> list:
    return [p for p in (getattr(order, "packages", None) or []) if (p.vendor_status or "") != "cancelled"]


def fee_was_earned(delivery) -> bool:
    """The rider made the trip and the customer wasn't there to take it, so the
    delivery fee is kept (D12)."""
    return delivery.failure_reason in CUSTOMER_SIDE_REASONS


def can_resell(delivery) -> bool:
    return delivery.failure_reason != "package_damaged"


def _order_vendor_ids(db: Session, order: Order) -> list[uuid.UUID]:
    ids = {item.vendor_user_id for item in order.items if item.vendor_user_id}
    if ids:
        return list(ids)
    rows = db.scalars(
        select(Product.vendor_user_id).where(
            Product.id.in_([i.product_id for i in order.items if i.product_id]),
            Product.vendor_user_id.is_not(None),
        )
    ).all()
    return list({r for r in rows if r})


# ---------------------------------------------------------------------------
# Requesting
# ---------------------------------------------------------------------------


def request_cancellation(
    db: Session,
    user: User,
    order_id: str,
    *,
    reason_code: str,
    note: str | None = None,
    actor_role: str = "customer",
) -> Order:
    """Ask to cancel. Finishes immediately when policy allows, else waits.

    The distinction matters to the shopper: "cancelled" and "we've asked the
    seller" are different promises, and showing the first when the second is
    true is how people end up believing a parcel is not coming when it is.
    """
    order = _load(db, order_id)

    if actor_role == "customer" and order.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found.")

    allowed = {"customer": CUSTOMER_REASONS, "vendor": VENDOR_REASONS, "admin": ADMIN_REASONS}[actor_role]
    if reason_code not in allowed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="That cancellation reason is not one we recognise.",
        )

    decision = st.can_request_cancellation(
        order,
        actor_role=actor_role,
        payment_attempt_open=_has_open_payment_attempt(db, order),
        back_at_shop=bool(returned_deliveries(db, order)),
        part_sent=len(_live_packages(order)) > 1 and bool(_sent_packages(db, order)),
    )
    if not decision.allowed:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=decision.reason)

    now = datetime.now(UTC)
    order.cancellation_requested_at = now
    order.cancellation_requested_by = user.id
    order.cancellation_requested_role = actor_role
    order.cancellation_reason_code = reason_code
    order.cancellation_reason = note or reason_code.replace("_", " ").capitalize()

    if decision.requires_review:
        order.cancellation_status = st.CANCEL_REQUESTED
        record_order_status_event(
            db,
            order,
            status="cancellation_requested",
            actor_role=actor_role,
            note=decision.reason,
        )
        db.commit()
        db.refresh(order)
        for vendor_id in _order_vendor_ids(db, order):
            _notify(
                db,
                vendor_id,
                to_shop=True,
                order=order,
                kind="order_cancellation_requested",
                title="Cancellation requested",
                body=f"The buyer asked to cancel order #{order.order_number}. Please respond.",
                accent="warning",
            )
        _notify(
            db,
            order.user_id,
            order=order,
            kind="order_cancellation_requested",
            title="Cancellation requested",
            body=decision.reason or "We've received your cancellation request.",
        )
        db.commit()
        return order

    return _finalise_cancellation(db, order, actor_role=actor_role, decided_by=user)


def decide_cancellation(
    db: Session,
    user: User,
    order_id: str,
    *,
    approve: bool,
    note: str | None = None,
    actor_role: str = "vendor",
) -> Order:
    """A vendor or admin answering a held request."""
    order = _load(db, order_id)

    if actor_role == "vendor" and user.id not in _order_vendor_ids(db, order):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found.")

    # A shop answers for its own package, never for another shop's.
    live = _live_packages(order)
    own = next((p for p in live if p.vendor_user_id == user.id), None) if actor_role == "vendor" else None
    sent = _sent_packages(db, order)
    decision = st.can_decide_cancellation(
        order, approve=approve, sent=own in sent if own is not None else bool(sent)
    )
    if not decision.allowed:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=decision.reason)
    if approve and actor_role == "vendor" and len(live) > 1:
        if own is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="You've already cancelled your part of this order."
            )
        cancel_vendor_package(
            db, user, order_id, user.id, reason_code="buyer_requested", note=note, actor_role="vendor"
        )
        return _load(db, order_id)

    order.cancellation_decided_at = datetime.now(UTC)
    order.cancellation_decided_by = user.id
    order.cancellation_decision_note = note

    if not approve:
        order.cancellation_status = st.CANCEL_REJECTED
        record_order_status_event(
            db, order, status="cancellation_rejected", actor_role=actor_role, note=note
        )
        db.commit()
        db.refresh(order)
        _notify(
            db,
            order.user_id,
            order=order,
            kind="order_cancellation_rejected",
            title="Cancellation declined",
            body=note or f"Your cancellation request for #{order.order_number} was declined.",
        )
        db.commit()
        return order

    return _finalise_cancellation(db, order, actor_role=actor_role, decided_by=user)


# ---------------------------------------------------------------------------
# Finalising
# ---------------------------------------------------------------------------


def _finalise_cancellation(
    db: Session, order: Order, *, actor_role: str, decided_by: User
) -> Order:
    """Stop the order and, if money was taken, open a refund for it.

    `payment_status` is deliberately left alone. Whether ODOS took money is a
    fact about the past and cancelling does not change it — overwriting it was
    exactly the bug that left fourteen orders unable to say whether they had
    ever been paid.
    """
    now = datetime.now(UTC)
    # Read before anything moves: these are the trips that came back undelivered.
    returned = returned_deliveries(db, order)
    order.status = st.ORDER_CANCELLED
    order.cancellation_status = st.CANCEL_COMPLETED
    order.cancelled_at = now
    order.progress = 0
    order.tracking_eta = None
    order.cancellation_decided_at = order.cancellation_decided_at or now
    order.cancellation_decided_by = order.cancellation_decided_by or decided_by.id

    _restore_inventory(db, order, back_at_shop=bool(returned) and all(map(can_resell, returned)))
    # After the release, not before: release skips packages already marked
    # cancelled (their stock came back when they were cancelled on their own).
    _cancel_live_packages(order, now=now)

    refund: OrderRefund | None = None
    if st.refund_is_owed(order):
        refund = _open_refund(
            db, order, initiated_by=decided_by, include_delivery=not returned or not all(map(fee_was_earned, returned))
        )
        order.refund_status = st.REFUND_PENDING
    else:
        order.refund_status = st.REFUND_NOT_APPLICABLE
        give_back_agreements(db, order)

    record_order_status_event(
        db,
        order,
        status="cancelled",
        actor_role=actor_role,
        note=order.cancellation_reason,
    )
    db.commit()
    db.refresh(order)

    if refund is not None and paid_from_wallet(order):
        refund_wallet_payments_now(db, order, decided_by, actor_role=actor_role)
        db.refresh(order)

    body = f"Order #{order.order_number} has been cancelled."
    if refund is not None and paid_from_wallet(order):
        body += f" {cedis(refund.amount)} is back in your ODOS wallet."
    elif refund is not None:
        body += f" A refund of {cedis(refund.amount)} is being processed."
    _notify(
        db,
        order.user_id,
        order=order,
        kind="order_cancelled",
        title="Order cancelled",
        body=body,
        accent="warning",
    )
    # Only paid orders reach a vendor, so a cancelled one disappearing from their
    # list is otherwise unexplained — and a vendor who sees "refund" without
    # context reasonably assumes it is coming out of their money. It is not: they
    # are settled on delivery, this order was never delivered, and ODOS is still
    # holding the payment. Saying so is the difference between a notice and a scare.
    vendor_body = f"Order #{order.order_number} was cancelled. Do not prepare or dispatch it."
    if refund is not None:
        vendor_body += " ODOS is refunding the customer, and nothing is owed by you."
    # Unpaid orders never reached a vendor, so they hear nothing about them
    # (BIZ-002: vendors were told "Paid order cancelled" about orders they
    # could not see).
    vendors_to_tell = _order_vendor_ids(db, order) if st.refund_is_owed(order) else []
    for vendor_id in vendors_to_tell:
        _notify(
            db,
            vendor_id,
            to_shop=True,
            order=order,
            kind="order_cancelled",
            title="Paid order cancelled",
            body=vendor_body,
            accent="warning",
        )
    db.commit()
    db.refresh(order)
    return order


def _cancel_live_packages(order: Order, *, now: datetime) -> None:
    """Close every package that is still open, then re-derive the order.

    Vendor screens read the package, not the order. A whole-order cancel used
    to stop at the order row, so the vendor's list, detail and dashboard kept
    saying "confirmed" for an order that was cancelled and refunded (INT-003).
    Delivered packages are left alone -- a delivered bag is a return, not a
    cancellation -- though whole-order cancellation is refused after dispatch
    anyway.
    """
    from app.services.order_package_service import recompute_order_rollup

    packages = list(getattr(order, "packages", None) or [])
    if not packages:
        return
    for package in packages:
        stage = (package.vendor_status or "").strip().lower()
        if stage in {"cancelled", "delivered"}:
            continue
        package.vendor_status = "cancelled"
        package.cancelled_at = package.cancelled_at or now
        package.cancellation_reason = package.cancellation_reason or order.cancellation_reason
    recompute_order_rollup(order)
    # The roll-up derives status from packages; a cancelled order stays
    # cancelled whatever a delivered straggler says.
    order.status = st.ORDER_CANCELLED
    order.cancelled_at = order.cancelled_at or now


def _restore_inventory(db: Session, order: Order, *, back_at_shop: bool = False) -> None:
    """Give back exactly the stock this order holds, once (D1).

    It used to add every line's quantity back whatever had been taken, so
    cancelling an *unpaid* order -- which had taken nothing -- created stock
    (BIZ-001). `release_order_inventory` knows what the order holds and
    refuses to give it back twice; goods already dispatched come back through
    a return instead, unless the rider brought them back (`back_at_shop`).
    """
    from app.services.order_reservation_service import release_order_inventory

    release_order_inventory(
        db, order, note=f"Order #{order.order_number} cancelled", back_at_shop=back_at_shop
    )


def _open_refund(
    db: Session,
    order: Order,
    *,
    initiated_by: User,
    vendor_user_id=None,
    include_delivery: bool = True,
) -> OrderRefund:
    existing = open_refund_for(db, order, vendor_user_id)
    if existing is not None:
        return existing

    quote = quote_refund(db, order, vendor_user_id=vendor_user_id, include_delivery=include_delivery)
    refund = OrderRefund(
        id=uuid.uuid4(),
        reference=refund_reference(),
        order_id=order.id,
        vendor_user_id=vendor_user_id,
        amount=quote.amount,
        items_amount=quote.items_amount,
        delivery_amount=quote.delivery_amount,
        discount_withheld=quote.discount_withheld,
        gateway_fee_withheld=quote.gateway_fee_withheld,
        status="pending",
        reason_code=order.cancellation_reason_code,
        reason_note=order.cancellation_reason,
        initiated_by=initiated_by.id,
    )
    db.add(refund)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return open_refund_for(db, order, vendor_user_id)
    return refund


# ---------------------------------------------------------------------------
# Refund lifecycle
# ---------------------------------------------------------------------------


def mark_refund_paid(
    db: Session,
    admin: User,
    refund_id: uuid.UUID,
    *,
    provider_reference: str,
    note: str | None = None,
) -> OrderRefund:
    """Record that the money actually went back.

    KutanaPay has no refund endpoint, so this is the authoritative step and a
    transfer reference is mandatory. Without one, "refunded" is a word someone
    typed rather than evidence of anything.
    """
    refund = db.get(OrderRefund, refund_id, with_for_update=True)
    if not refund:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Refund not found.")
    if refund.status == "successful":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That refund is already recorded as paid out.",
        )

    decision = st.can_mark_refund_successful(provider_reference)
    if not decision.allowed:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=decision.reason)

    refund.status = "successful"
    refund.provider_reference = provider_reference.strip()
    refund.confirmed_by = admin.id
    refund.confirmed_at = datetime.now(UTC)
    refund.reason_note = note or refund.reason_note

    order = db.get(Order, refund.order_id)
    if order:
        paid_back = refunded_total(db, order) + float(refund.amount or 0)
        order.refund_status = (
            st.REFUND_SUCCESSFUL
            if paid_back >= float(order.total_amount or 0) - 0.01
            else st.REFUND_PARTIAL
        )
        record_order_status_event(
            db,
            order,
            status="refund_completed",
            actor_role="admin",
            note=f"{refund.reference} · {provider_reference}",
        )
    # The treasury side of the refund (D26, BIZ-045): cash out and the
    # release of what was reserved for the vendor. Never booked before.
    from app.controllers.finance_controller import record_order_refund_adjustments

    record_order_refund_adjustments(db, refund)
    db.commit()
    db.refresh(refund)

    if order:
        _notify(
            db,
            order.user_id,
            order=order,
            kind="order_refund_successful",
            title="Refund sent",
            body=f"Your refund of {cedis(refund.amount)} for #{order.order_number} has been paid out.",
            accent="success",
        )
        db.commit()
    return refund


def settle_refund_to_wallet(
    db: Session,
    actor: User,
    refund_id: uuid.UUID,
    *,
    actor_role: str = "admin",
    note: str | None = None,
) -> OrderRefund:
    """Pay a refund into the shopper's ODOS wallet.

    mark_refund_paid exists because KutanaPay has no refund endpoint: the money
    moves by bank or mobile transfer and somebody types the reference back in. That
    reference is mandatory there for a good reason — without it, "refunded" is a
    word someone typed rather than evidence of anything.

    This route needs no typed reference, and not because the rule was relaxed. The
    transfer is one ODOS performs itself, so it produces its own evidence: the
    wallet transaction. Its id becomes the reference. The requirement that a refund
    be backed by a record of money moving is unchanged; what changed is that the
    record is generated rather than asserted.

    It also lands instantly, which is the point for the shopper.
    """
    refund = db.get(OrderRefund, refund_id, with_for_update=True)
    if not refund:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Refund not found.")
    if refund.status == "successful":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That refund is already recorded as paid out.",
        )

    # Imported here rather than at module scope: customer_wallet_controller imports
    # from this module, and a top-level import closes the cycle.
    from app.controllers.customer_wallet_controller import (
        credit_customer_wallet_for_order_refund,
    )

    transaction = credit_customer_wallet_for_order_refund(db, refund)
    if transaction is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This refund could not be paid into a wallet. Settle it as a transfer instead.",
        )

    refund.status = "successful"
    # The evidence, generated rather than taken on trust.
    refund.provider_reference = f"wallet:{transaction.id}"
    refund.confirmed_by = actor.id
    refund.confirmed_at = datetime.now(UTC)
    refund.reason_note = note or refund.reason_note

    order = db.get(Order, refund.order_id)
    if order:
        paid_back = refunded_total(db, order) + float(refund.amount or 0)
        order.refund_status = (
            st.REFUND_SUCCESSFUL
            if paid_back >= float(order.total_amount or 0) - 0.01
            else st.REFUND_PARTIAL
        )
        record_order_status_event(
            db,
            order,
            status="refund_completed",
            actor_role=actor_role,
            note=f"{refund.reference} · paid into ODOS wallet",
        )
    # The treasury side of the refund (D26, BIZ-045).
    from app.controllers.finance_controller import record_order_refund_adjustments

    record_order_refund_adjustments(db, refund)
    db.commit()
    db.refresh(refund)
    return refund


def paid_from_wallet(order: Order) -> bool:
    """Whether the shopper paid for this order out of their ODOS wallet."""
    return "wallet" in {
        str(getattr(order, "payment_provider", None) or "").strip().lower(),
        str(getattr(order, "payment_type", None) or "").strip().lower(),
    }


def refund_wallet_payments_now(db: Session, order: Order, actor: User, *, actor_role: str) -> None:
    """Pay any refund owed on a wallet-paid order straight back into the wallet.

    The money came out of the wallet with no one approving it, so putting it back
    needs no one either. Before this, a wallet-paid cancellation opened a refund
    that sat in the admin queue, where the only button was "Mark paid" with a
    mobile money or bank reference -- a transfer that would never happen (STG-1).
    Cards and mobile money still go through the queue: that money left ODOS and
    has to be sent back by hand.
    """
    if not paid_from_wallet(order):
        return
    pending = (
        db.query(OrderRefund)
        .filter(OrderRefund.order_id == order.id, OrderRefund.status == "pending")
        .all()
    )
    for refund in pending:
        try:
            settle_refund_to_wallet(
                db,
                actor,
                refund.id,
                actor_role=actor_role,
                note="Paid back to the ODOS wallet it came from",
            )
        except HTTPException:
            # Leave it in the admin queue rather than fail the cancellation.
            db.rollback()


def mark_refund_failed(
    db: Session, admin: User, refund_id: uuid.UUID, *, reason: str
) -> OrderRefund:
    """A transfer that did not go through. The order stays cancelled."""
    refund = db.get(OrderRefund, refund_id, with_for_update=True)
    if not refund:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Refund not found.")
    if refund.status == "successful":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That refund has already been paid out.",
        )

    refund.status = "failed"
    refund.failure_reason = reason
    refund.confirmed_by = admin.id
    refund.confirmed_at = datetime.now(UTC)

    order = db.get(Order, refund.order_id)
    if order:
        order.refund_status = st.REFUND_FAILED
        record_order_status_event(
            db, order, status="refund_failed", actor_role="admin", note=reason
        )
    db.commit()
    db.refresh(refund)

    if order:
        _notify(
            db,
            order.user_id,
            order=order,
            kind="order_refund_failed",
            title="Refund needs attention",
            body=f"Your refund for #{order.order_number} did not go through. We're on it.",
            accent="warning",
        )
        db.commit()
    return refund


# ---------------------------------------------------------------------------
# Admin and vendor queues
# ---------------------------------------------------------------------------


def list_refunds(
    db: Session,
    *,
    status_filter: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[OrderRefund]:
    """The refund desk. Ordered oldest-first on purpose: a refund waiting three
    days matters more than one raised this morning."""
    query = select(OrderRefund).order_by(OrderRefund.created_at.asc())
    cleaned = (status_filter or "").strip().lower()
    if cleaned and cleaned != "all":
        query = query.where(OrderRefund.status == cleaned)
    return list(db.scalars(query.offset(offset).limit(limit)).all())


def list_refund_payloads(
    db: Session,
    *,
    status_filter: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[AdminOrderRefundRead]:
    """`list_refunds`, plus the order and payee context a transfer needs.

    Built here rather than by widening OrderRefundRead, so customer contact
    details never ride along on the shopper's own order payload.
    """
    rows = list_refunds(db, status_filter=status_filter, limit=limit, offset=offset)
    if not rows:
        return []

    orders = {
        order.id: order
        for order in db.scalars(
            select(Order)
            .options(selectinload(Order.items))
            .where(Order.id.in_({row.order_id for row in rows}))
        ).all()
    }

    payloads: list[AdminOrderRefundRead] = []
    for row in rows:
        order = orders.get(row.order_id)
        vendor = db.get(User, row.vendor_user_id) if row.vendor_user_id else None
        payloads.append(
            AdminOrderRefundRead(
                **OrderRefundRead.model_validate(row).model_dump(),
                order_id=row.order_id,
                order_number=order.order_number if order else "",
                customer_name=order.address_full_name if order else None,
                customer_phone=order.address_phone if order else None,
                vendor_user_id=row.vendor_user_id,
                vendor_name=(vendor.full_name or vendor.email) if vendor else None,
                order_total=float(order.total_amount or 0) if order else 0.0,
                order_refunded_total=refunded_total(db, order) if order else 0.0,
            )
        )
    return payloads


def list_cancellation_requests(
    db: Session,
    *,
    vendor_user_id=None,
    limit: int = 50,
    offset: int = 0,
) -> list[Order]:
    """Cancellations awaiting a decision, oldest first.

    Scoped to one vendor's own orders when a vendor asks, so the queue can be
    served to either audience from one place without leaking across shops.
    """
    query = (
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.cancellation_status == st.CANCEL_REQUESTED)
        .order_by(Order.cancellation_requested_at.asc())
    )
    rows = list(db.scalars(query.offset(offset).limit(limit * 4 if vendor_user_id else limit)).all())
    if vendor_user_id is None:
        return rows[:limit]
    mine = [order for order in rows if vendor_user_id in _order_vendor_ids(db, order)]
    return mine[:limit]


def settle_cancelled_package(
    db: Session,
    order: Order,
    package,
    *,
    initiated_by: User,
    previous_stage: str,
    lost: bool = False,
) -> OrderRefund | None:
    """The money and stock consequences of one package being cancelled.

    Shared with `update_vendor_order_status`, which marks a package cancelled
    straight from the fulfilment ladder. That path used to end there — the bag
    was marked cancelled and nothing else happened, so a vendor could cancel a
    paid package and the shopper got no refund and the stock never came back,
    while the web UI told them a refund was on its way. Both paths now land
    here so a cancelled package always costs the same thing.

    `previous_stage` is the package's stage *before* it was marked cancelled.
    Both callers overwrite `vendor_status` first, so reading it here would
    always see "cancelled" and the dispatch check below would never fire.

    `lost`: the package never came back from an ODOS rider, so nothing is
    restocked, and the delivery fee is refunded because nothing was delivered.

    Does not commit: the caller owns the transaction.
    """
    vendor_user_id = package.vendor_user_id if package is not None else None

    # Only before dispatch. Once a parcel is in a van the goods are not on a
    # shelf, and adding them back would oversell.
    from app.services.order_reservation_service import order_holds_inventory

    # And only if the order holds stock at all: an unpaid legacy order took
    # none, so there is nothing to give back (BIZ-001). Lines restocked here are
    # skipped by a later whole-order release (see release_order_inventory).
    dispatched = (previous_stage or "").strip().lower() in st.AFTER_DISPATCH
    returned = returned_delivery(db, order, package) if dispatched and package is not None else None
    on_the_shelf = not dispatched or (returned is not None and can_resell(returned))
    if on_the_shelf and order_holds_inventory(order):
        for item in order.items:
            if vendor_user_id is not None and item.vendor_user_id != vendor_user_id:
                continue
            if not item.product_id:
                continue
            product = db.get(Product, item.product_id)
            if product is not None:
                record_stock_change(
                    db,
                    product,
                    new_stock=int(product.stock or 0) + int(item.quantity or 0),
                    reason="return_restock",
                    reference_type="order",
                    reference_id=str(order.id),
                    note=f"Package cancelled on order #{order.order_number}",
                )

    refund: OrderRefund | None = None
    if st.refund_is_owed(order):
        # D12: before dispatch the shopper gets the package's delivery fee back
        # too; once it has left with a courier that trip was made and is kept.
        # Unless it came back for a reason that wasn't the shopper's.
        refund = _open_refund(
            db,
            order,
            initiated_by=initiated_by,
            vendor_user_id=vendor_user_id,
            include_delivery=(
                not dispatched or lost or (returned is not None and not fee_was_earned(returned))
            ),
        )
        order.refund_status = st.REFUND_PENDING

    if package is not None:
        # A rider on the way to collect this bag shouldn't get there for nothing.
        # When the whole order closes, delivery_order_sync does the same.
        from app.services.delivery_order_sync import call_off_package

        call_off_package(db, order, package)

    # The parent order only closes when nothing is left to fulfil.
    live_packages = [
        p for p in (order.packages or []) if (p.vendor_status or "") != "cancelled"
    ]
    if not live_packages:
        order.status = st.ORDER_CANCELLED
        order.cancellation_status = st.CANCEL_COMPLETED
        order.cancelled_at = datetime.now(UTC)
        order.tracking_eta = None
    elif package is not None:
        # When every other shop has already delivered, this was the last thing
        # outstanding: the order is finished, and can be returned and reviewed.
        from app.services.loyalty_service import award_order_loyalty_points
        from app.services.order_package_service import recompute_order_rollup

        recompute_order_rollup(order)
        if order.status == st.ORDER_DELIVERED:
            order.tracking_eta = None
            try:
                award_order_loyalty_points(db, order)
            except Exception:
                logger.exception("Failed to award loyalty points for order %s", order.id)

    return refund


def cancel_vendor_package(
    db: Session,
    actor: User,
    order_id: str,
    vendor_user_id,
    *,
    reason_code: str,
    note: str | None = None,
    actor_role: str = "vendor",
) -> OrderRefund | None:
    """Cancel one vendor's part of a multi-vendor order.

    The other vendors' packages are untouched — one shop running out of stock
    is not a reason to unwind a basket that three shops could otherwise fill.
    The refund covers only the cancelled lines plus that package's own delivery,
    with the cart discount apportioned by line value so the surviving items keep
    the share they earned.
    """
    order = _load(db, order_id)

    # Validated for the same reason the shopper path validates: the code ends
    # up in the timeline and in what the shopper is told, so it cannot be an
    # arbitrary string a caller invented.
    allowed = {"vendor": VENDOR_REASONS, "admin": ADMIN_REASONS}.get(actor_role, VENDOR_REASONS)
    if reason_code not in allowed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="That cancellation reason is not one we recognise.",
        )

    if actor_role == "vendor" and actor.id != vendor_user_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found.")
    if vendor_user_id not in _order_vendor_ids(db, order):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That vendor has nothing on this order.",
        )
    if st.order_is_closed(order):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This order is {order.status} and cannot be changed.",
        )

    package = next(
        (p for p in (order.packages or []) if p.vendor_user_id == vendor_user_id), None
    )
    previous_stage = (package.vendor_status or "") if package is not None else st.vendor_stage(order)
    if previous_stage == "cancelled":
        # Its money and stock have been given back. Once.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="That part of the order is already cancelled."
        )
    if package is not None:
        if previous_stage in st.AFTER_DISPATCH and returned_delivery(db, order, package) is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="That package has already been dispatched and cannot be cancelled here.",
            )
        package.vendor_status = "cancelled"

    refund = settle_cancelled_package(
        db, order, package, initiated_by=actor, previous_stage=previous_stage
    )

    record_order_status_event(
        db,
        order,
        status="vendor_package_cancelled",
        actor_role=actor_role,
        note=note or reason_code,
    )
    db.commit()
    if refund is not None:
        refund_wallet_payments_now(db, order, actor, actor_role=actor_role)
        db.refresh(order)

    _notify(
        db,
        order.user_id,
        order=order,
        kind="order_item_cancelled",
        # When that seller's package was the whole order, say so; "part of
        # your order" read wrong on a single-seller order (A5-R8, UX-034).
        title=(
            "Your order was cancelled"
            if order.status == st.ORDER_CANCELLED
            else "Part of your order was cancelled"
        ),
        body=(
            (
                f"The seller accepted your request on order #{order.order_number}."
                if reason_code == "buyer_requested"
                else f"The seller on order #{order.order_number} cannot fulfil it."
                if order.status == st.ORDER_CANCELLED
                else f"One seller on order #{order.order_number} cannot fulfil their items."
            )
            + (
                f" {cedis(refund.amount)} is back in your ODOS wallet."
                if refund and paid_from_wallet(order)
                else f" A refund of {cedis(refund.amount)} is being processed."
                if refund
                else ""
            )
        ),
        accent="warning",
    )
    db.commit()
    return refund
