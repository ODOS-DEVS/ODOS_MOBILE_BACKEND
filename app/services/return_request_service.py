"""Shared return-request status transitions for admin and vendor flows —
the single place that money actually moves for a return, and the single
place that decides whether a status transition is legal. Both the admin
and vendor endpoints delegate here rather than keeping their own copies,
so the state machine and the concurrency guard below can't drift out of
sync between the two roles."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.controllers.customer_wallet_controller import credit_customer_wallet_for_return
from app.controllers.finance_controller import record_refund_adjustments
from app.controllers.notification_controller import create_notification_event
from app.controllers.wallet_controller import (
    publish_vendor_wallet_updates,
    reverse_vendor_wallet_for_return_request,
)
from app.core.config import settings
from app.models import Order, OrderItem, ReturnRequest, ReturnStatusEvent, User
from app.services.loyalty_service import reverse_order_loyalty_points
from app.services.push_service import dispatch_customer_return_push

SUPPORTED_RETURN_REQUEST_STATUSES = {
    "requested",
    "under_review",
    "approved",
    "awaiting_return",
    "received",
    "rejected",
    "refunded",
    "exchanged",
}

VENDOR_RETURN_REQUEST_STATUSES = {
    "under_review",
    "approved",
    "awaiting_return",
    "received",
    "rejected",
    "refunded",
}

TERMINAL_RETURN_STATUSES = {"rejected", "refunded", "exchanged"}

# Money may only move once the goods are accounted for. Reaching "refunded"
# from "approved" or "awaiting_return" means paying out for an item nobody has
# confirmed came back, so it is allowed only when the return has been waived
# deliberately (return_waived) -- a damaged item the seller does not want
# returned, say. Omission is not a waiver.
STATUSES_REQUIRING_GOODS_ACCOUNTED = {"refunded", "exchanged"}

# What a request may move to *from* its current status. Non-terminal statuses
# may also stay put (e.g. an admin editing just the note) — terminal ones may
# not, which is what actually stops the same request from being refunded (or
# rejected, or exchanged) more than once.
ALLOWED_RETURN_STATUS_TRANSITIONS: dict[str, set[str]] = {
    "requested": {
        "requested", "under_review", "approved", "awaiting_return",
        "rejected", "refunded", "exchanged",
    },
    "under_review": {
        "under_review", "approved", "awaiting_return",
        "rejected", "refunded", "exchanged",
    },
    "approved": {"approved", "awaiting_return", "received", "rejected", "refunded", "exchanged"},
    "awaiting_return": {"awaiting_return", "received", "rejected", "refunded", "exchanged"},
    "received": {"received", "refunded", "exchanged", "rejected"},
    "rejected": set(),
    "refunded": set(),
    "exchanged": set(),
}

_STATUS_COPY = {
    "requested": "Return request reopened",
    "under_review": "Return request under review",
    "approved": "Return approved",
    "awaiting_return": "Send the item back",
    "received": "Item received",
    "rejected": "Return request declined",
    "refunded": "Refund completed",
    "exchanged": "Exchange completed",
}

_STATUS_BODY = {
    "under_review": "We are looking at your request.",
    "approved": "Your return was approved.",
    "awaiting_return": "Hand the item to the courier or drop it at the store.",
    "received": "The seller has confirmed your item arrived.",
    "rejected": "Your return request was declined.",
    "refunded": "The refund is now in your ODOS wallet.",
    "exchanged": "Your exchange has been completed.",
}


class ReturnWindowClosedError(ValueError):
    def __init__(self, days: int) -> None:
        super().__init__(
            f"Returns close {days} days after delivery, and that window has passed "
            "for this order."
        )


class ReturnRequestError(ValueError):
    """Base class for return-request status-change failures. Callers can
    catch this alone (instead of the specific subclasses) and always get a
    safe, user-facing message via str(exc)."""


class ReturnGoodsNotAccountedError(ReturnRequestError):
    """Refunding before the item is back, without an explicit waiver."""

    def __init__(self) -> None:
        super().__init__(
            "Confirm the item was received before refunding, or waive the return "
            "explicitly if the seller does not want it back."
        )


class ReturnRequestNotFoundError(ReturnRequestError):
    def __init__(self) -> None:
        super().__init__("That return request was not found.")


class ReturnRequestIllegalTransitionError(ReturnRequestError):
    def __init__(self, current_status: str, next_status: str) -> None:
        self.current_status = current_status
        self.next_status = next_status
        if current_status in TERMINAL_RETURN_STATUSES:
            message = (
                f"This return request is already {current_status.replace('_', ' ')} "
                "and can't be changed again."
            )
        else:
            message = (
                f"Can't move a return request from {current_status.replace('_', ' ')} "
                f"to {next_status.replace('_', ' ')}."
            )
        super().__init__(message)


logger = logging.getLogger(__name__)


@dataclass
class ReturnRequestChangeResult:
    request: ReturnRequest
    changed_wallet_vendor_id: uuid.UUID | None


def goods_are_accounted_for(
    *, received_at: datetime | None, return_waived: bool
) -> bool:
    """True when it is safe to settle money on a return.

    Either the item is physically back (received_at), or someone deliberately
    waived the return -- a damaged item the seller does not want returned. An
    unset received_at with no waiver means nobody has confirmed anything, which
    is the case this exists to stop.
    """
    return received_at is not None or bool(return_waived)


def pending_refund(request: ReturnRequest) -> float:
    if request.refund_amount is not None:
        return request.refund_amount
    return request.order_item.unit_price * request.quantity


def exceeds_vendor_self_refund_limit(amount: float | None) -> bool:
    """True when a refund is large enough to need ODOS approval.

    Bounds what a single compromised or over-generous seller account can pay
    out without anyone at ODOS seeing it.
    """
    if amount is None:
        return False
    return float(amount) > float(settings.vendor_self_refund_limit)


def record_return_status_event(
    db: Session,
    request: ReturnRequest,
    *,
    status: str,
    actor_role: str,
    actor_id: uuid.UUID | None = None,
    note: str | None = None,
    refund_amount: float | None = None,
    event_metadata: dict | None = None,
) -> ReturnStatusEvent:
    """Append one immutable entry to a return's history. Caller owns the commit."""
    event = ReturnStatusEvent(
        return_request_id=request.id,
        status=status,
        actor_role=actor_role,
        actor_id=actor_id,
        note=note,
        refund_amount=refund_amount,
        event_metadata=event_metadata,
    )
    db.add(event)
    return event


def _load_return_request_for_update(db: Session, request_id: str) -> ReturnRequest | None:
    """Row-locks the return request for the rest of the caller's transaction.

    This is the serialization point that stops two concurrent callers — an
    admin and a vendor acting on the same request, or a doubled-up/retried
    request — from both processing the same refund. The second caller blocks
    here until the first commits, then re-reads the now-updated status and is
    rejected by the transition check below instead of moving money twice."""
    return db.scalar(
        select(ReturnRequest)
        .options(
            selectinload(ReturnRequest.order).selectinload(Order.items),
            selectinload(ReturnRequest.order).selectinload(Order.user),
            selectinload(ReturnRequest.order).selectinload(Order.return_requests),
            selectinload(ReturnRequest.order_item),
            selectinload(ReturnRequest.reviewed_by_user),
        )
        .where(ReturnRequest.id == request_id)
        .with_for_update()
        # Or a caller that already loaded it keeps the status from before the wait.
        .execution_options(populate_existing=True)
    )


def units_refunded_before(db: Session, order_item_id, *, exclude_request_id=None) -> int:
    """Units of this line already refunded through other returns.

    Refunds and vendor reversals are computed cumulatively from it, so
    consecutive partial returns add up to exactly the line (BIZ-027).
    """
    query = select(func.coalesce(func.sum(ReturnRequest.quantity), 0)).where(
        ReturnRequest.order_item_id == order_item_id,
        ReturnRequest.status == "refunded",
    )
    if exclude_request_id is not None:
        query = query.where(ReturnRequest.id != exclude_request_id)
    return int(db.scalar(query) or 0)


def _paid_for_units(db: Session, request: ReturnRequest) -> float:
    from app.services.finance_math import line_paid_amount, voucher_store_id_for

    return line_paid_amount(
        request.order,
        request.order_item,
        request.quantity,
        voucher_store_id=voucher_store_id_for(db, request.order),
        units_before=units_refunded_before(db, request.order_item_id, exclude_request_id=request.id),
    )


def refunded_share(db: Session, request: ReturnRequest) -> float:
    """How much of what the units cost went back to the customer, from 0 to 1."""
    paid = _paid_for_units(db, request)
    if paid <= 0 or request.refund_amount is None:
        return 1.0
    return min(float(request.refund_amount) / paid, 1.0)


def _refund_ceiling(db: Session, request: ReturnRequest) -> float:
    """Most this return may refund: paid-for value of the units, within what is left of the order."""
    from app.services.finance_math import round_money
    from app.services.refund_service import refunded_total

    order = request.order
    item = request.order_item
    if order is None or item is None:
        return round_money(float(item.unit_price) * request.quantity) if item is not None else 0.0
    paid_for_units = _paid_for_units(db, request)
    already_returned = float(
        db.scalar(
            select(func.coalesce(func.sum(ReturnRequest.refund_amount), 0)).where(
                ReturnRequest.order_id == order.id,
                ReturnRequest.id != request.id,
                ReturnRequest.status == "refunded",
            )
        )
        or 0
    )
    left = float(order.total_amount or 0) - already_returned - refunded_total(db, order)
    return round_money(max(min(paid_for_units, left), 0.0))


def apply_return_request_status_change(
    db: Session,
    request_id: str,
    *,
    status: str,
    note: str | None,
    refund_amount: float | None,
    # Nullable because ODOS itself can move a request when the vendor window expires,
    # and no account is behind that. The column has always allowed it.
    reviewed_by_user_id: uuid.UUID | None,
    max_refund_amount: float | None = None,
    actor_role: str = "admin",
    waive_return: bool = False,
    received_condition_note: str | None = None,
) -> ReturnRequestChangeResult:
    if status not in SUPPORTED_RETURN_REQUEST_STATUSES:
        raise ReturnRequestError("Unsupported return request status.")

    request = _load_return_request_for_update(db, request_id)
    if not request:
        raise ReturnRequestNotFoundError()

    allowed_next = ALLOWED_RETURN_STATUS_TRANSITIONS.get(request.status, set())
    if status not in allowed_next:
        raise ReturnRequestIllegalTransitionError(request.status, status)

    # Only a genuine first-time move into "refunded" should ever touch money —
    # without this, re-saving an already-refunded request (blocked above in
    # practice, but kept as an explicit guard here too) could double-credit.
    is_new_refund = status == "refunded" and request.status != "refunded"

    if waive_return:
        request.return_waived = True

    # Record custody before settling. "received" is the only status that proves
    # the goods came back, so it is what the refund guard below looks for.
    if status == "awaiting_return" and request.collected_at is None:
        request.collected_at = datetime.now(UTC)
    if status == "received" and request.received_at is None:
        request.received_at = datetime.now(UTC)
        request.received_by_user_id = reviewed_by_user_id
        if received_condition_note is not None:
            request.received_condition_note = received_condition_note

    # Paying out for an item nobody has confirmed came back is the expensive
    # failure mode here, so it has to be chosen rather than fallen into.
    if status in STATUSES_REQUIRING_GOODS_ACCOUNTED and not goods_are_accounted_for(
        received_at=request.received_at, return_waived=request.return_waived
    ):
        raise ReturnGoodsNotAccountedError()

    request.status = status
    if note is not None:
        request.admin_note = note
    request.reviewed_by_user_id = reviewed_by_user_id
    request.reviewed_at = datetime.now(UTC)

    # The ceiling is what the shopper paid for these units, and never more
    # than is left of the order's total after earlier refunds (BIZ-005). The
    # caller's `max_refund_amount` (unit price x quantity) can only lower it.
    paid_ceiling = _refund_ceiling(db, request)
    if max_refund_amount is not None:
        paid_ceiling = min(paid_ceiling, round(float(max_refund_amount), 2))

    if refund_amount is not None:
        if refund_amount > paid_ceiling:
            raise ReturnRequestError(
                f"Refund amount can't exceed what was paid for the item ({paid_ceiling:.2f})."
            )
        request.refund_amount = round(refund_amount, 2)
    elif status == "refunded" and request.refund_amount is None:
        request.refund_amount = paid_ceiling
    if is_new_refund and request.refund_amount is not None:
        # Requests opened before this fix stored the sticker price.
        request.refund_amount = min(round(float(request.refund_amount), 2), paid_ceiling)

    request.resolved_at = datetime.now(UTC) if status in TERMINAL_RETURN_STATUSES else None

    changed_wallet_vendor_id: uuid.UUID | None = None
    if is_new_refund:
        changed_wallet_vendor_id = reverse_vendor_wallet_for_return_request(db, request)
        record_refund_adjustments(db, request)
        credit_customer_wallet_for_return(db, request)

        # Points are redeemable for wallet cash, so leaving them untouched on
        # a refunded order turns buy-earn-return into a withdrawal. Reversed
        # proportionally to the refund, and never below a zero balance.
        if request.order:
            try:
                reverse_order_loyalty_points(
                    db, request.order, float(request.refund_amount or 0)
                )
            except Exception:
                logger.exception(
                    "Failed to reverse loyalty points for return %s", request.id
                )

    record_return_status_event(
        db,
        request,
        status=status,
        actor_role=actor_role,
        actor_id=reviewed_by_user_id,
        note=note,
        refund_amount=request.refund_amount if is_new_refund else None,
        event_metadata={"waived": True} if waive_return else None,
    )

    title = _STATUS_COPY.get(status, "Return request updated")
    body = _STATUS_BODY.get(status) or f"{request.order_item.title}: {status.replace('_', ' ')}."
    return_event = create_notification_event(
        db,
        request.order.user,
        kind="return_updated",
        title=title,
        body=body,
        icon="swap-horizontal-outline",
        accent=(
            "warning"
            if status in {"requested", "under_review"}
            else "success"
            if status in {"approved", "refunded", "exchanged"}
            else "warning"
        ),
        action_label="View order",
        route_type="order",
        route_target_id=str(request.order_id),
        image_key=request.order_item.image_key,
    )
    dispatch_customer_return_push(
        user=request.order.user,
        title=title,
        body=body,
        order_id=request.order_id,
        notification_event=return_event,
    )
    db.commit()
    db.refresh(request)

    if changed_wallet_vendor_id:
        publish_vendor_wallet_updates(changed_wallet_vendor_id)

    from app.controllers.order_controller import _broadcast_order_realtime

    _broadcast_order_realtime(db, request.order)

    return ReturnRequestChangeResult(
        request=request,
        changed_wallet_vendor_id=changed_wallet_vendor_id,
    )


def update_vendor_return_request(
    db: Session,
    user: User,
    return_request_id: str,
    *,
    status: str,
    vendor_note: str | None,
) -> ReturnRequest:
    if status not in VENDOR_RETURN_REQUEST_STATUSES:
        raise ReturnRequestError("That return status is not supported for vendors.")

    owned_request_id = db.scalar(
        select(ReturnRequest.id)
        .join(OrderItem, ReturnRequest.order_item_id == OrderItem.id)
        .where(
            ReturnRequest.id == return_request_id,
            OrderItem.vendor_user_id == user.id,
        )
    )
    if not owned_request_id:
        raise ReturnRequestNotFoundError()

    # A vendor settles small refunds themselves; above the configured limit an
    # admin has to. This bounds what a single compromised or over-generous
    # seller account can pay out, and puts the expensive cases in front of ODOS.
    if status == "refunded":
        request = db.get(ReturnRequest, return_request_id)
        if exceeds_vendor_self_refund_limit(pending_refund(request)):
            raise ReturnRequestError(
                f"Refunds above GH₵{float(settings.vendor_self_refund_limit):.2f} are settled by ODOS. "
                + (
                    "The item is marked received, so there's nothing more for you to do."
                    if request.status == "received"
                    else "Mark the item received and ODOS will settle it."
                )
            )

    result = apply_return_request_status_change(
        db,
        return_request_id,
        status=status,
        note=vendor_note,
        refund_amount=None,
        reviewed_by_user_id=user.id,
        actor_role="vendor",
    )
    return result.request
