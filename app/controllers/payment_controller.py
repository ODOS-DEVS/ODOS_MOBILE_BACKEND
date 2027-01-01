from __future__ import annotations

import hashlib
import html
import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import HTTPException, Request, status
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.controllers.customer_wallet_controller import reconcile_wallet_topup_by_reference
from app.controllers.finance_controller import record_payment_collection
from app.controllers.order_controller import (
    _broadcast_order_realtime,
    _dispatch_order_push,
    _dispatch_vendor_new_order_alerts,
    activate_order_after_payment,
    prepare_order_for_checkout,
)
from app.controllers.wallet_controller import (
    publish_vendor_wallet_updates,
    reconcile_paystack_transfer_event,
)
from app.core.config import settings
from app.core.event_types import CHECKOUT_STARTED, PAYMENT_ATTEMPT
from app.core.return_urls import (
    FORWARDED_GATEWAY_PARAMS,
    client_return_url,
    safe_return_url,
)
from app.helpers.event_context import request_ip, request_user_agent
from app.models import Order, PaymentTransaction, PaymentWebhookEvent, User
from app.schemas.order import OrderRead
from app.schemas.payment import (
    CheckoutSessionCreate,
    CheckoutSessionRead,
    PaymentVerificationRead,
)
from app.services.event_log_service import record_user_event
from app.services.finance_math import amount_from_subunit, amount_to_subunit
from app.services.kutanapay_service import (
    cancel_checkout as kutanapay_cancel_checkout,
)
from app.services.kutanapay_service import (
    create_checkout as kutanapay_create_checkout,
)
from app.services.kutanapay_service import (
    ensure_kutanapay_configured,
)
from app.services.kutanapay_service import (
    generate_reference as generate_kutanapay_reference,
)
from app.services.kutanapay_service import (
    get_checkout as kutanapay_get_checkout,
)
from app.services.kutanapay_service import (
    normalize_status as kutanapay_normalize_status,
)
from app.services.kutanapay_service import (
    parse_amount_to_subunit as kutanapay_parse_amount_to_subunit,
)
from app.services.kutanapay_service import (
    verify_webhook_signature as verify_kutanapay_signature,
)
from app.services.money_text import cedis
from app.services.negotiation_service import give_back_agreements, retake_agreements_for_paid_order
from app.services.order_expiry_service import lapse_unpaid_order
from app.services.order_state_service import ORDER_PENDING_PAYMENT, SETTLED_PAYMENT_STATUSES
from app.services.paystack_service import (
    initialize_transaction,
    verify_transaction,
    verify_webhook_signature,
)
from app.services.sms_service import notify_admins_by_sms

logger = logging.getLogger(__name__)

PENDING_PROVIDER_STATUSES = {"pending", "ongoing", "processing", "queued"}
CANCELLED_PROVIDER_STATUSES = {"abandoned", "cancelled"}
FAILED_PROVIDER_STATUSES = {"failed", "reversed"}


def _append_query_params(url: str, **params: str | None) -> str:
    parsed_url = urlsplit(url)
    query = dict(parse_qsl(parsed_url.query, keep_blank_values=True))
    for key, value in params.items():
        if value is not None:
            query[key] = value
    return urlunsplit(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            parsed_url.path,
            urlencode(query),
            parsed_url.fragment,
        )
    )


def _merge_query_params(url: str, params: dict[str, str | None]) -> str:
    parsed_url = urlsplit(url)
    query = dict(parse_qsl(parsed_url.query, keep_blank_values=True))
    for key, value in params.items():
        if value is not None:
            query[key] = value
    return urlunsplit(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            parsed_url.path,
            urlencode(query),
            parsed_url.fragment,
        )
    )


def _preferred_channel(payment_type: str) -> str | None:
    normalized = payment_type.strip().lower()
    if normalized == "card":
        return "card"
    if normalized in {"momo", "mobile_money"}:
        return "mobile_money"
    return None


def _serialize_payment_verification(
    order: Order,
    payment_transaction: PaymentTransaction,
    *,
    provider_status: str,
    message: str,
) -> PaymentVerificationRead:
    return PaymentVerificationRead(
        order=OrderRead.model_validate(order),
        reference=payment_transaction.reference,
        payment_status=order.payment_status,
        provider_status=provider_status,
        paid_at=payment_transaction.paid_at,
        verified_at=payment_transaction.verified_at,
        message=message,
    )


def _load_payment_transaction_for_user(
    db: Session,
    *,
    user_id: uuid.UUID,
    reference: str,
) -> PaymentTransaction:
    transaction = db.scalar(
        select(PaymentTransaction)
        .options(
            selectinload(PaymentTransaction.order).selectinload(Order.items),
            selectinload(PaymentTransaction.order).selectinload(Order.return_requests),
            selectinload(PaymentTransaction.order).selectinload(Order.user),
        )
        .where(
            PaymentTransaction.reference == reference,
            PaymentTransaction.user_id == user_id,
        )
    )
    if not transaction or not transaction.order:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That payment session was not found.",
        )
    return transaction


def _mark_payment_as_unsuccessful(
    order: Order,
    payment_transaction: PaymentTransaction,
    *,
    provider_status: str,
    gateway_response: str | None,
    now: datetime,
) -> None:
    if provider_status in CANCELLED_PROVIDER_STATUSES:
        mapped_status = "cancelled"
    elif provider_status in FAILED_PROVIDER_STATUSES:
        mapped_status = "failed"
    else:
        mapped_status = "pending"
    if mapped_status == "pending" and payment_transaction.status == "expired":
        # Still unanswered at the gateway, but its order already lapsed (D13):
        # it stays expired rather than looking like a live checkout.
        mapped_status = "expired"
    payment_transaction.status = mapped_status
    payment_transaction.gateway_response = gateway_response
    payment_transaction.verified_at = now
    payment_transaction.last_checked_at = now
    if order.payment_status != "paid" and (order.status or "").lower() not in _CLOSED_BEFORE_PAYMENT:
        order.payment_status = mapped_status


def _format_gateway_response(gateway_response: str | None) -> str | None:
    if not gateway_response:
        return None
    cleaned = gateway_response.strip()
    if not cleaned:
        return None
    if cleaned.endswith((".", "!", "?")):
        return cleaned
    return f"{cleaned}."


#: What a provider's bare status word means to the person who was paying. KutanaPay
#: answers with nothing but the word, and "failed." is not an explanation.
_STATUS_WORD_MESSAGES = {
    **dict.fromkeys(
        ("failed", "rejected", "declined", "reversed"),
        "Your payment didn't go through, and you haven't been charged.",
    ),
    **dict.fromkeys(
        ("cancelled", "canceled", "abandoned"),
        "The payment was cancelled, and you haven't been charged.",
    ),
    **dict.fromkeys(
        ("expired", "timeout"),
        "The payment wasn't approved in time, and you haven't been charged.",
    ),
    **dict.fromkeys(
        ("pending", "processing", "created", "ongoing", "queued"),
        "We're still waiting for this payment to be confirmed.",
    ),
}


def _unsuccessful_payment_message(
    *,
    payment_status: str,
    gateway_response: str | None,
) -> str:
    """The provider's own explanation when it gave one, otherwise ours."""
    said = _format_gateway_response(gateway_response)
    if said:
        return _STATUS_WORD_MESSAGES.get(said.rstrip(".").strip().lower(), said)
    if payment_status in {"cancelled", "pending"}:
        return _STATUS_WORD_MESSAGES[payment_status]
    return _STATUS_WORD_MESSAGES["failed"]


#: An order in one of these states was closed before its payment landed.
_CLOSED_BEFORE_PAYMENT = frozenset({"cancelled", "expired", "payment_failed"})


def _why_order_cannot_be_fulfilled(db: Session, order: Order) -> tuple[str, str] | None:
    """(reason_code, shopper-facing reason) when a paid order cannot go ahead.

    Checked before activation, after the money has landed (D13):

    * A seller suspended after the order was placed (BIZ-020 reopen). The
      shopper could still pay the open checkout; the order then went to
      processing and the locked-out vendor was alerted to ship it.
    * An agreed price given back when this payment looked failed, and since used
      to pay for another order.
    * An order placed before stock reservations existed, whose stock has since
      sold out (BIZ-004 legacy path). Activation raised 409 after the capture
      and the order stuck in pending with the money taken and no refund.

    The legacy stock is taken here, inside a savepoint, so a shortage rolls
    back cleanly and activation then finds the order already reserved.
    """
    from app.models import Store
    from app.models.user import VendorStatus
    from app.services.inventory_service import SELLABLE_STORE_STATUSES
    from app.services.order_reservation_service import take_inventory_for_legacy_paid_order

    vendor_ids = {item.vendor_user_id for item in order.items if item.vendor_user_id}
    if not retake_agreements_for_paid_order(db, order):
        return ("price_already_used", "its agreed price had already paid for another order")

    if vendor_ids:
        suspended = db.scalar(
            select(User.id)
            .where(User.id.in_(vendor_ids), User.vendor_status == VendorStatus.SUSPENDED)
            .limit(1)
        )
        closed_store = db.scalar(
            select(Store.id)
            .where(
                Store.vendor_user_id.in_(vendor_ids),
                Store.deleted_at.is_(None),
                Store.status.not_in(SELLABLE_STORE_STATUSES),
            )
            .limit(1)
        )
        if suspended is not None or closed_store is not None:
            return (
                "vendor_issue",
                "the seller is not taking orders at the moment",
            )

    if order.inventory_state is None:
        savepoint = db.begin_nested()
        try:
            take_inventory_for_legacy_paid_order(db, order)
            savepoint.commit()
        except HTTPException as exc:
            savepoint.rollback()
            return ("out_of_stock", str(exc.detail).rstrip(".").lower() or "it sold out")
    return None


def _close_unfulfillable_order(db: Session, order: Order, *, reason_code: str, reason: str) -> None:
    """Close an order that was paid but cannot go ahead, giving back what it holds."""
    from app.controllers.order_cancellation_controller import _cancel_live_packages
    from app.services.order_reservation_service import release_order_inventory

    now = datetime.now(UTC)
    order.status = "cancelled"
    order.cancelled_at = now
    order.cancellation_reason_code = reason_code
    order.cancellation_reason = f"Closed before it could start: {reason}."
    release_order_inventory(db, order, note=f"Order #{order.order_number} could not go ahead")
    _cancel_live_packages(order, now=now)
    order.status = "cancelled"


def _refund_payment_for_closed_order(
    db: Session,
    order: Order,
    payment_transaction: PaymentTransaction,
    *,
    reason: str | None = None,
) -> PaymentVerificationRead:
    """Money arrived for an order that was already cancelled or had lapsed.

    It used to be activated as if nothing had happened: status back to
    processing, stock taken again, the vendor alerted to ship an order they had
    been told to drop -- while `cancellation_status` still said completed
    (BIZ-003). Now the payment is recorded (the ledger must show the money
    came in), the order stays closed, a refund for the full amount is opened,
    and only the shopper is told. The vendor never hears of it.
    """
    from app.controllers.order_cancellation_controller import _notify, _open_refund
    from app.services import order_state_service as st

    order.payment_reference = payment_transaction.reference
    order.payment_provider = payment_transaction.provider
    order.payment_status = "paid"
    order.paid_at = payment_transaction.paid_at
    record_payment_collection(
        db,
        order,
        payment_transaction,
        processor_fee_amount=amount_from_subunit(payment_transaction.processor_fee_subunit),
    )
    refund = _open_refund(db, order, initiated_by=order.user)
    order.refund_status = st.REFUND_PENDING
    from app.services.order_timeline_service import record_order_status_event

    record_order_status_event(
        db,
        order,
        status="late_payment_refund",
        actor_role="system",
        note=f"Payment {payment_transaction.reference} arrived after the order was {order.status}; refund {refund.reference} opened.",
    )
    db.commit()
    db.refresh(order)
    _notify(
        db,
        order.user_id,
        order=order,
        kind="order_refund_pending",
        title="We're refunding your payment",
        body=(
            f"Your payment for #{order.order_number} arrived after the order was "
            f"{order.status}. We're refunding {cedis(float(refund.amount or 0))}."
            if reason is None
            else f"Order #{order.order_number} couldn't go ahead because {reason}. "
            f"We're refunding your payment of {cedis(float(refund.amount or 0))}."
        ),
        accent="warning",
    )
    db.commit()
    return _serialize_payment_verification(
        order,
        payment_transaction,
        provider_status="success",
        message="This order was already closed, so your payment is being refunded.",
    )


def _lock_order(db: Session, order: Order) -> Order:
    """The order with its row held and read again.

    The webhook and the client's own verify call routinely arrive together —
    the app calls verify the moment Paystack returns, which is roughly when
    the webhook fires. Whichever comes second has to see what the first did,
    or it settles the payment twice, or marks a paid order failed.

    populate_existing is required: SQLAlchemy would otherwise hand back the
    already-loaded instance from the identity map, so the lock would be held
    while payment_status was still read from a stale in-memory value.
    """
    return (
        db.scalar(
            select(Order)
            .where(Order.id == order.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        or order
    )


def _already_settled(
    db: Session, order: Order, payment_transaction: PaymentTransaction
) -> PaymentVerificationRead:
    """Nothing the gateway says later reopens an order whose money already came in."""
    db.commit()
    db.refresh(order)
    db.refresh(payment_transaction)
    return _serialize_payment_verification(
        order, payment_transaction, provider_status="success", message="Payment confirmed successfully."
    )


def _apply_successful_payment(
    db: Session,
    payment_transaction: PaymentTransaction,
    provider_payload: dict,
) -> PaymentVerificationRead:
    order = payment_transaction.order
    if not order or not order.user:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't load the order tied to this payment.",
        )

    order = _lock_order(db, order)
    if order.payment_status in SETTLED_PAYMENT_STATUSES:
        return _already_settled(db, order, payment_transaction)

    now = datetime.now(UTC)
    paid_at = provider_payload.get("paid_at") or provider_payload.get("created_at")
    preferred_paid_at = None
    if isinstance(paid_at, str) and paid_at:
        try:
            preferred_paid_at = datetime.fromisoformat(paid_at.replace("Z", "+00:00"))
        except ValueError:
            preferred_paid_at = None

    payment_transaction.status = "paid"
    payment_transaction.gateway_response = provider_payload.get("gateway_response")
    payment_transaction.provider_transaction_id = (
        str(provider_payload.get("id")) if provider_payload.get("id") is not None else None
    )
    payment_transaction.processor_fee_subunit = int(provider_payload.get("fees") or 0)
    payment_transaction.authorization_data = provider_payload.get("authorization")
    payment_transaction.raw_response = provider_payload
    payment_transaction.paid_at = preferred_paid_at or payment_transaction.paid_at or now
    payment_transaction.verified_at = now
    payment_transaction.last_checked_at = now

    if (order.status or "").lower() in _CLOSED_BEFORE_PAYMENT:
        return _refund_payment_for_closed_order(db, order, payment_transaction)
    blocker = _why_order_cannot_be_fulfilled(db, order)
    if blocker is not None:
        reason_code, reason = blocker
        _close_unfulfillable_order(db, order, reason_code=reason_code, reason=reason)
        return _refund_payment_for_closed_order(db, order, payment_transaction, reason=reason)
    payment_event = activate_order_after_payment(db, order.user, order)
    order.payment_reference = payment_transaction.reference
    order.payment_provider = payment_transaction.provider
    order.payment_status = "paid"
    order.paid_at = payment_transaction.paid_at
    record_payment_collection(
        db,
        order,
        payment_transaction,
        processor_fee_amount=amount_from_subunit(payment_transaction.processor_fee_subunit),
    )
    db.commit()
    db.refresh(order)
    _dispatch_order_push(
        user=order.user,
        title="Payment confirmed",
        body=f"Order #{order.order_number} is paid. We’ll let you know when the seller accepts it.",
        order=order,
        notification_event=payment_event,
    )
    db.commit()
    db.refresh(order)
    _broadcast_order_realtime(db, order)
    _dispatch_vendor_new_order_alerts(db, order)
    db.commit()

    return _serialize_payment_verification(
        order,
        payment_transaction,
        provider_status="success",
        message="Payment confirmed successfully.",
    )


def _tell_finance_of_a_wrong_amount(
    db: Session, order: Order, transaction: PaymentTransaction, paid_subunit: int | None, currency: str
) -> None:
    """The gateway took money that doesn't match the order. The order stays unpaid, so
    unless a person sends the money back nobody would ever know it was there."""
    paid = "an unknown amount" if paid_subunit is None else f"{currency} {paid_subunit / 100:.2f}"
    due = f"{transaction.currency} {transaction.amount_subunit / 100:.2f}"
    logger.error("Order %s was paid %s but costs %s (payment %s)", order.order_number, paid, due, transaction.reference)
    notify_admins_by_sms(
        db,
        feature="payouts",
        message=f"ODOS: {order.order_number} was paid {paid} but costs {due}. It is not marked as paid. Check the payment and refund the shopper.",
    )


def _reconcile_payment_transaction(
    db: Session,
    payment_transaction: PaymentTransaction,
    provider_payload: dict,
) -> PaymentVerificationRead:
    order = payment_transaction.order
    if not order:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The order linked to this payment could not be found.",
    )

    provider_status = str(provider_payload.get("status") or "").strip().lower()
    amount_subunit = int(provider_payload.get("amount") or 0)
    currency = str(provider_payload.get("currency") or payment_transaction.currency).upper()
    now = datetime.now(UTC)

    order = _lock_order(db, order)
    if order.payment_status in SETTLED_PAYMENT_STATUSES:
        return _already_settled(db, order, payment_transaction)
    payment_transaction.raw_response = provider_payload
    payment_transaction.last_checked_at = now

    if amount_subunit != payment_transaction.amount_subunit or currency != payment_transaction.currency:
        first_time = payment_transaction.status != "failed"
        payment_transaction.status = "failed"
        payment_transaction.verified_at = now
        payment_transaction.gateway_response = "Transaction amount or currency mismatch."
        order.payment_status = "failed"
        _release_agreements(db, order)
        db.commit()
        db.refresh(order)
        if first_time and provider_status == "success":
            _tell_finance_of_a_wrong_amount(db, order, payment_transaction, amount_subunit, currency)
        return _serialize_payment_verification(
            order,
            payment_transaction,
            provider_status=provider_status or "failed",
            message="Payment verification failed because the amount did not match the order.",
        )

    if provider_status == "success":
        return _apply_successful_payment(db, payment_transaction, provider_payload)

    if provider_status in PENDING_PROVIDER_STATUSES:
        _mark_payment_as_unsuccessful(
            order,
            payment_transaction,
            provider_status="pending",
            gateway_response=provider_payload.get("gateway_response"),
            now=now,
        )
        db.commit()
        db.refresh(order)
        return _serialize_payment_verification(
            order,
            payment_transaction,
            provider_status=provider_status,
            message=_unsuccessful_payment_message(
                payment_status=payment_transaction.status,
                gateway_response=provider_payload.get("gateway_response"),
            ),
        )

    _mark_payment_as_unsuccessful(
        order,
        payment_transaction,
        provider_status=provider_status or "failed",
        gateway_response=provider_payload.get("gateway_response"),
        now=now,
    )
    # Terminal only. A payment the gateway still calls pending may yet succeed,
    # and handing the agreement back now would let the shopper spend it twice.
    if order.payment_status in {"failed", "cancelled"}:
        _release_agreements(db, order)
    db.commit()
    db.refresh(order)
    return _serialize_payment_verification(
        order,
        payment_transaction,
        provider_status=provider_status or "failed",
        message=_unsuccessful_payment_message(
            payment_status=payment_transaction.status,
            gateway_response=provider_payload.get("gateway_response"),
        ),
    )


def _release_agreements(db: Session, order) -> None:
    """Hand back any negotiated agreement this unpaid order was holding.

    Best effort: a shopper whose payment just failed should not also be shown an
    error because the tidy-up did. The agreement expiring on its own is a far
    smaller harm than a 500 on top of a declined card.
    """
    try:
        give_back_agreements(db, order)
    except Exception:
        logger.warning(
            "Could not release negotiated agreements for order %s", order.id, exc_info=True
        )


def _refuse_free_order(order: Order) -> None:
    """No gateway takes a payment of nothing, so the wallet places these."""
    if amount_to_subunit(order.total_amount) <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="There is nothing to pay on this order. Choose your ODOS wallet to place it.",
        )


def _ensure_gateway_available() -> None:
    """Refuse checkout when no gateway can take the payment.

    Skipped under simulation, which is permitted precisely because no gateway is
    configured — the guard would otherwise reject every simulated checkout before it
    began, which is exactly what it did on first deploy.
    """
    if settings.payments_are_simulated:
        return
    ensure_kutanapay_configured()


def simulated_checkout(request: Request, *, reference: str, redirect_url: str) -> dict:
    """Stand in for KutanaPay where no gateway exists, returning its shape.

    The URL points at a page on this API that asks what the payment did. Whatever is
    answered is fed through the same reconciliation the live webhook uses, so the
    amount check, the order lock and the ledger entries all run for real — only the
    gateway is absent.
    """
    base = str(request.base_url).rstrip("/")
    return {
        "id": f"sim_{reference}",
        "checkout_url": f"{base}/api/payments/simulated/{reference}",
        "payment_reference": reference,
        "expires_at": None,
        "redirect_url": redirect_url,
    }


def _booking_landing(landing: str | None, transaction, *, paid: bool) -> str | None:
    """Where to send a shopper after a booking payment is settled.

    The stored redirect is the one the checkout built, which already names the
    booking and the kind. Appending the outcome lets the page say "paid" or
    "didn't go through" without asking the API again -- it still verifies, but
    it can say the right thing while it does rather than showing a spinner and
    then a surprise.
    """

    if not landing:
        return None
    separator = "&" if "?" in landing else "?"
    return f"{landing}{separator}payment={'paid' if paid else 'failed'}"


def simulated_payment_outcome(
    db: Session,
    *,
    reference: str,
    outcome: str,
) -> tuple[PaymentVerificationRead | dict, str | None]:
    """Settle a simulated payment and hand back where the customer should land.

    The first element is a `PaymentVerificationRead` for an order and a plain
    dict for a booking, which has no order to put in one. The only caller
    discards it and uses the landing URL; it is returned at all so a future
    caller has something to assert on.

    Refuses outright wherever a real payment could be taken — see
    settings.payments_are_simulated. A 404 rather than a 403: on production this
    endpoint should not appear to exist.
    """
    if not settings.payments_are_simulated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")

    transaction = db.scalar(
        select(PaymentTransaction).where(PaymentTransaction.reference == reference)
    )
    if transaction is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown payment reference.")

    if transaction.provider != "simulated":
        # A transaction created against the real gateway must never be settled here,
        # even if the box is later reconfigured for simulation.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found.")

    landing = (transaction.authorization_data or {}).get("redirect_url")

    # The amount is taken from our own record, so the amount check in reconciliation
    # passes for a success and the rest of the path runs exactly as it would live.
    payload = {
        "status": "success" if outcome == "success" else "failed",
        "amount": transaction.amount_subunit,
        "currency": transaction.currency,
        "gateway_response": "Simulated payment (staging)",
    }

    # A booking settles through the booking path, not the order reconciler:
    # it holds money in escrow rather than fulfilling a basket, and sending it
    # through the wrong one would leave the hold unset and the provider
    # uncredited. Same split the real gateway already makes between its
    # webhook handlers.
    if transaction.booking_id is not None:
        from app.controllers.booking_payment_controller import settle_booking_payment

        # KutanaPay's vocabulary, since that is what the booking path reads.
        payload["status"] = "paid" if outcome == "success" else "failed"
        result = settle_booking_payment(db, transaction, payload)

        # No `PaymentVerificationRead` here. It requires an `OrderRead`, and a
        # booking has no order -- constructing one raised a ValidationError
        # *after* the payment had already been settled and committed, so the
        # booking went paid and the shopper was shown "Something went wrong on
        # our end". The caller only wants somewhere to send them.
        paid = bool(result.get("paid"))
        return (
            {
                "reference": transaction.reference,
                "booking_id": str(transaction.booking_id),
                "paid": paid,
                "payment_status": result.get("payment_status"),
            },
            _booking_landing(landing, transaction, paid=paid),
        )

    return _reconcile_payment_transaction(db, transaction, payload), landing


def create_checkout_session(
    db: Session,
    request: Request,
    current_user: User,
    payload: CheckoutSessionCreate,
) -> CheckoutSessionRead:
    if payload.payment_type.strip().lower() == "wallet":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="In-app wallet payments must use POST /wallet/customer/checkout.",
        )

    reference = f"odos-{uuid.uuid4().hex}"
    order = prepare_order_for_checkout(
        db,
        current_user,
        payload,
        payment_provider="paystack",
        payment_reference=reference,
    )
    _refuse_free_order(order)
    app_callback_url = _append_query_params(
        client_return_url(payload.callback_url, "odosmobileexpo://payments/return"),
        orderId=str(order.id),
    )
    app_cancel_url = _append_query_params(
        client_return_url(
            payload.cancel_url or payload.callback_url, "odosmobileexpo://payments/return"
        ),
        orderId=str(order.id),
        cancelled="1",
        reference=reference,
    )
    callback_url = _append_query_params(
        str(request.url_for("paystack_checkout_redirect")),
        return_url=app_callback_url,
    )
    cancel_url = _append_query_params(
        str(request.url_for("paystack_checkout_redirect")),
        return_url=app_cancel_url,
    )
    preferred_channels = _preferred_channel(payload.payment_type)
    try:
        paystack_response = initialize_transaction(
            email=current_user.email,
            amount_subunit=amount_to_subunit(order.total_amount),
            reference=reference,
            callback_url=callback_url,
            cancel_url=cancel_url,
            currency=settings.paystack_currency,
            channels=preferred_channels,
            metadata={
                "order_id": str(order.id),
                "order_number": order.order_number,
                "user_id": str(current_user.id),
                "payment_type": payload.payment_type,
            },
        )
    except HTTPException as exc:
        if preferred_channels and exc.status_code == status.HTTP_502_BAD_GATEWAY:
            paystack_response = initialize_transaction(
                email=current_user.email,
                amount_subunit=amount_to_subunit(order.total_amount),
                reference=reference,
                callback_url=callback_url,
                cancel_url=cancel_url,
                currency=settings.paystack_currency,
                channels=None,
                metadata={
                    "order_id": str(order.id),
                    "order_number": order.order_number,
                    "user_id": str(current_user.id),
                    "payment_type": payload.payment_type,
                },
            )
        else:
            raise
    response_data = paystack_response.get("data", {})
    transaction = PaymentTransaction(
        order_id=order.id,
        user_id=current_user.id,
        provider="paystack",
        reference=reference,
        access_code=response_data.get("access_code"),
        authorization_url=response_data.get("authorization_url"),
        currency=settings.paystack_currency,
        amount_subunit=amount_to_subunit(order.total_amount),
        status="pending",
        preferred_channel=_preferred_channel(payload.payment_type),
    )
    db.add(transaction)
    db.commit()
    record_user_event(
        db,
        user_id=str(current_user.id),
        event_type=CHECKOUT_STARTED,
        action="commerce.checkout_started",
        entity_type="order",
        entity_id=str(order.id),
        metadata={
            "order_number": order.order_number,
            "payment_type": payload.payment_type,
            "amount": order.total_amount,
        },
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    record_user_event(
        db,
        user_id=str(current_user.id),
        event_type=PAYMENT_ATTEMPT,
        action="commerce.payment_attempt",
        entity_type="payment_transaction",
        entity_id=reference,
        metadata={
            "order_id": str(order.id),
            "provider": "paystack",
            "amount": order.total_amount,
        },
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    return CheckoutSessionRead(
        order_id=order.id,
        order_number=order.order_number,
        reference=reference,
        authorization_url=response_data["authorization_url"],
        access_code=response_data["access_code"],
        amount=order.total_amount,
        currency=settings.paystack_currency,
        payment_status=order.payment_status,
    )


def paystack_checkout_redirect(
    request: Request,
    *,
    return_url: str,
) -> HTMLResponse:
    # SEC-003: only ever bounce back to ODOS (web origins this deployment
    # trusts, or the app's own scheme), and forward only the parameters the
    # gateway adds -- not whatever else a crafted link put on the query string.
    merged_return_url = _merge_query_params(
        safe_return_url(return_url),
        {key: request.query_params.get(key) for key in FORWARDED_GATEWAY_PARAMS},
    )
    escaped_return_url = html.escape(merged_return_url, quote=True)
    # json.dumps does not escape `<`, so a path containing `</script>` would
    # close the script element; \u003c-escape it like the web's JSON-LD does.
    script_return_url = (
        json.dumps(merged_return_url)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    html_body = f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <meta http-equiv="refresh" content="0;url={escaped_return_url}" />
    <title>Returning to ODOS</title>
    <style>
      :root {{
        color-scheme: light;
      }}
      body {{
        margin: 0;
        min-height: 100vh;
        display: grid;
        place-items: center;
        background: #f8fafc;
        color: #0f172a;
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      }}
      .card {{
        width: min(92vw, 28rem);
        background: #ffffff;
        border-radius: 1.5rem;
        padding: 2rem;
        box-shadow: 0 18px 50px rgba(15, 23, 42, 0.12);
        text-align: center;
      }}
      h1 {{
        margin: 0 0 0.75rem;
        font-size: 1.2rem;
      }}
      p {{
        margin: 0 0 1.25rem;
        color: #475569;
        line-height: 1.5;
      }}
      a {{
        display: inline-block;
        padding: 0.85rem 1.2rem;
        border-radius: 999px;
        background: #111827;
        color: #ffffff;
        text-decoration: none;
        font-weight: 600;
      }}
    </style>
  </head>
  <body>
    <main class="card">
      <h1>Returning to ODOS</h1>
      <p>Your payment is done here. We’re sending you back to the app now.</p>
      <a href="{escaped_return_url}">Return to ODOS</a>
    </main>
    <script>
      window.location.replace({script_return_url});
    </script>
  </body>
</html>"""
    return HTMLResponse(content=html_body)


def verify_checkout_session(
    db: Session,
    current_user: User,
    reference: str,
) -> PaymentVerificationRead:
    payment_transaction = _load_payment_transaction_for_user(
        db,
        user_id=current_user.id,
        reference=reference,
    )
    # Dispatch on the provider that actually took the money. Sending a
    # KutanaPay reference to Paystack's verify endpoint returns "transaction
    # not found", which would surface to the customer as a failed payment they
    # had in fact completed.
    if payment_transaction.provider == "kutanapay":
        return _verify_kutanapay_payment(db, payment_transaction)
    if payment_transaction.provider == "simulated":
        # Settled by the staging simulator, which ran the same reconciliation a live
        # payment would. There is no gateway to re-ask, so the recorded status is the
        # answer — without this the reference fell through to Paystack and the customer
        # was told payments were not configured while looking at a settled order.
        return _serialize_payment_verification(
            payment_transaction.order,
            payment_transaction,
            provider_status=payment_transaction.status,
            message=(
                "Payment confirmed successfully."
                if payment_transaction.status == "success"
                else "Your payment didn't go through, so this order was never confirmed."
            ),
        )
    if payment_transaction.provider == "ipay":
        # iPay was retired as the collections gateway. Rows created while it
        # was live still exist and must not be re-verified against Paystack,
        # which would report a completed payment as failed. They are terminal:
        # whatever they settled as at the time is what they stay.
        return _serialize_payment_verification(
            payment_transaction.order,
            payment_transaction,
            provider_status=payment_transaction.status,
            message="This payment was taken by a provider we no longer use. "
            "Its recorded status is final.",
        )
    verification_response = verify_transaction(reference)
    provider_payload = verification_response.get("data", {})
    return _reconcile_payment_transaction(db, payment_transaction, provider_payload)


def handle_paystack_webhook(
    db: Session,
    *,
    raw_body: bytes,
    signature: str | None,
) -> dict[str, bool]:
    if not verify_webhook_signature(raw_body, signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Paystack webhook signature.",
        )

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The webhook payload was not valid JSON.",
        ) from exc

    event_type = str(payload.get("event") or "").strip().lower()
    event_data = payload.get("data") or {}
    reference = event_data.get("reference")

    # Two dedup keys, because they fail in different ways.
    #
    # The raw-body digest catches a byte-identical retry, which is the common
    # case. It misses a retry whose body differs in any field — a timestamp, an
    # ordering change — and then the same real-world event is processed twice.
    #
    # The semantic digest covers that: provider, event type, reference and the
    # provider's own transaction id identify the event itself rather than its
    # encoding. Downstream guards would still keep the money correct, but a
    # duplicate should be recognised here rather than surfacing as a constraint
    # violation three layers down.
    provider_event_id = event_data.get("id")
    semantic_digest = hashlib.sha256(
        "|".join(
            [
                "paystack",
                event_type,
                str(reference or ""),
                str(provider_event_id or ""),
            ]
        ).encode("utf-8")
    ).hexdigest()
    event_digest = hashlib.sha256(raw_body).hexdigest()

    # Only a delivery that was processed counts as seen. One that failed
    # mid-flight must be allowed to run again, which is the whole point of the
    # provider retrying.
    digests = (event_digest, semantic_digest)
    if db.scalar(
        select(PaymentWebhookEvent.id).where(
            PaymentWebhookEvent.event_digest.in_(digests),
            PaymentWebhookEvent.processing_status == "processed",
        )
    ):
        return {"received": True}

    def record(digest: str, body: dict, *, failure: str | None = None) -> None:
        event = db.scalar(select(PaymentWebhookEvent).where(PaymentWebhookEvent.event_digest == digest))
        if event is None:
            event = PaymentWebhookEvent(
                provider="paystack", event_type=event_type, event_digest=digest, reference=reference,
                signature=signature if digest == event_digest else None, payload=body,
            )
            db.add(event)
        event.processing_status = "failed" if failure else "processed"
        event.failure_reason = failure[:255] if failure else None
        event.processed_at = datetime.now(UTC)

    def save() -> None:
        try:
            db.commit()
        except IntegrityError:
            # The same event delivered twice at once. The other delivery wrote
            # its record first, and the work itself is safe to repeat.
            db.rollback()

    try:
        if event_type == "charge.success" and reference:
            payment_transaction = db.scalar(
                select(PaymentTransaction)
                .options(
                    selectinload(PaymentTransaction.order).selectinload(Order.items),
                    selectinload(PaymentTransaction.order).selectinload(Order.return_requests),
                    selectinload(PaymentTransaction.order).selectinload(Order.user),
                )
                .where(PaymentTransaction.reference == reference)
            )
            if payment_transaction:
                verification_response = verify_transaction(reference)
                _reconcile_payment_transaction(
                    db,
                    payment_transaction,
                    verification_response.get("data", {}),
                )
            else:
                reconcile_wallet_topup_by_reference(db, reference)
        elif event_type in {"transfer.success", "transfer.failed", "transfer.reversed"} and reference:
            changed_vendor_id = reconcile_paystack_transfer_event(
                db,
                reference=reference,
                event_type=event_type,
                transfer_payload=event_data if isinstance(event_data, dict) else {},
            )
            if changed_vendor_id:
                publish_vendor_wallet_updates(changed_vendor_id)
        # The work is saved before the note that it was done, so a clash over the
        # note can never undo it.
        db.commit()
        record(event_digest, payload)
        # The semantic key is its own row so a later, differently-encoded
        # delivery of the same event matches it.
        if provider_event_id is not None:
            record(semantic_digest, {"semantic_key_for": event_digest})
        save()
        return {"received": True}
    except Exception as exc:
        db.rollback()
        record(event_digest, payload, failure=str(exc) or type(exc).__name__)
        save()
        raise


# --------------------------------------------------------------------------
# KutanaPay hosted checkout
#
# Replaced iPay as the collections gateway. The flow is closer to Paystack's
# than iPay's was:
#
#   checkout  -> the gateway returns a checkout_url, handed straight to the app
#   webhook   -> signed with HMAC-SHA256 over the raw body, so the callback is
#                evidence rather than a hint; the amount is still re-checked
#                against the order, because a signature proves origin and not
#                correctness
#
# Payouts stay on Paystack; KutanaPay's public API covers checkouts only.
# --------------------------------------------------------------------------












# KutanaPay refuses a customer's 6th simultaneously-pending checkout:
#   "Customer <email> has reached the limit of 5 pending checkouts."
# Every checkout attempt creates a fresh order and a fresh checkout, so a
# customer who backs out and retries a few times reaches that limit and then
# cannot pay at all -- the next attempt surfaces as "the payment provider
# rejected this checkout", which says nothing about the real cause.
_STALE_CHECKOUT_WINDOW_MINUTES = 30
# Bounded because each cancellation is a separate HTTP round trip, and this
# runs inline before a customer's checkout opens. Their checkouts expire after
# about five minutes anyway, so anything beyond the most recent few has already
# stopped counting against the limit.
_MAX_STALE_CHECKOUTS_TO_CANCEL = 5


def _release_stale_checkouts(db: Session, user: User) -> None:
    """Cancel a customer's abandoned checkouts before opening another.

    Best effort throughout: a customer who cannot start a checkout because we
    failed to tidy up the last one is worse off than one carrying a stray
    pending record, so nothing here is allowed to raise.

    A transaction is only marked cancelled locally when the gateway confirms
    the cancellation. That ordering matters -- a checkout the customer has in
    fact just paid cannot be cancelled, `cancel_checkout` returns False for it,
    and recording it as cancelled on our side would strand a real payment in a
    status the reconciliation loop no longer looks at.
    """
    cutoff = datetime.now(UTC) - timedelta(minutes=_STALE_CHECKOUT_WINDOW_MINUTES)
    stale = list(
        db.scalars(
            select(PaymentTransaction)
            .where(
                PaymentTransaction.user_id == user.id,
                PaymentTransaction.provider == "kutanapay",
                PaymentTransaction.status == "pending",
                PaymentTransaction.provider_transaction_id.is_not(None),
                PaymentTransaction.created_at >= cutoff,
            )
            .order_by(PaymentTransaction.created_at.desc())
            .limit(_MAX_STALE_CHECKOUTS_TO_CANCEL)
        ).all()
    )

    for transaction in stale:
        try:
            if kutanapay_cancel_checkout(transaction.provider_transaction_id):
                transaction.status = "cancelled"
                transaction.gateway_response = "Superseded by a new checkout."
        except Exception:
            logger.warning(
                "Could not cancel stale KutanaPay checkout %s",
                transaction.reference,
                exc_info=True,
            )

    if stale:
        db.commit()


def _close_ended_checkouts(db: Session, user: User) -> None:
    """Lapse this shopper's orders whose checkout is over, so nothing can pay for them.

    Holding their stock for the rest of the hour would refuse the shopper their
    own last one.
    """
    ended = db.scalars(
        select(Order)
        .join(PaymentTransaction, PaymentTransaction.order_id == Order.id)
        .where(
            Order.user_id == user.id,
            Order.status == ORDER_PENDING_PAYMENT,
            PaymentTransaction.provider == "kutanapay",
            PaymentTransaction.status.in_(("cancelled", "failed")),
        )
        .limit(_MAX_STALE_CHECKOUTS_TO_CANCEL)
    ).all()
    for order in ended:
        lapse_unpaid_order(db, order, note="Replaced by a new checkout")


def create_kutanapay_checkout_session(
    db: Session,
    request: Request,
    current_user: User,
    payload: CheckoutSessionCreate,
) -> CheckoutSessionRead:
    if payload.payment_type.strip().lower() == "wallet":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="In-app wallet payments must use POST /wallet/customer/checkout.",
        )
    _ensure_gateway_available()
    _release_stale_checkouts(db, current_user)
    _close_ended_checkouts(db, current_user)

    reference = generate_kutanapay_reference()
    order = prepare_order_for_checkout(
        db,
        current_user,
        payload,
        # Recorded as it happened: an order settled by the simulator was never
        # near KutanaPay, and its record should not claim otherwise.
        payment_provider="simulated" if settings.payments_are_simulated else "kutanapay",
        payment_reference=reference,
    )
    _refuse_free_order(order)

    # The client tells us where it wants the customer back — the website sends
    # its own origin, the app sends its deep link — and the reference rides
    # along so the landing screen can verify without guessing.
    redirect_url = _append_query_params(
        client_return_url(payload.callback_url, "odosmobileexpo://payments/return"),
        reference=reference,
        orderId=str(order.id),
        # Named rather than inferred: the landing page may be opened on a
        # different device from the one that started the payment, where there
        # is no local record to tell an order from a wallet top-up.
        kind="order",
    )

    checkout = simulated_checkout(request, reference=reference, redirect_url=redirect_url) if settings.payments_are_simulated else kutanapay_create_checkout(
        # Cedis, not pesewas. KutanaPay quotes major units; the ledger below
        # stores subunits, which is why the two are converted separately.
        amount=order.total_amount,
        reference=reference,
        customer_email=current_user.email,
        customer_name=current_user.full_name,
        # The number the customer chose at checkout, not the one on their
        # profile. KutanaPay infers the mobile money network from this, so
        # sending the profile number routes the charge to whichever network
        # that happens to belong to -- a Telecel profile number silently
        # overrode a customer's MTN selection, and Telecel authorises by USSD
        # rather than a push prompt, so the payment simply never arrived.
        customer_phone=payload.payment_phone or current_user.phone_number,
        description=f"Order {order.order_number}",
        order_id=str(order.id),
        redirect_url=redirect_url,
    )

    transaction = PaymentTransaction(
        order_id=order.id,
        user_id=current_user.id,
        # Marked distinctly so a simulated payment can never be settled by the real
        # webhook, nor a real one by the simulator.
        provider="simulated" if settings.payments_are_simulated else "kutanapay",
        reference=reference,
        access_code=None,
        authorization_url=checkout["checkout_url"],
        currency=settings.kutanapay_currency,
        amount_subunit=amount_to_subunit(order.total_amount),
        status="pending",
        preferred_channel=None,
        # The gateway's own id, which GET and cancel are keyed on. It is not
        # our `reference`. Kept in the indexed column rather than in JSON
        # because the webhook looks a transaction up by it on every delivery,
        # and because _apply_successful_payment overwrites authorization_data.
        provider_transaction_id=str(checkout["id"]) if checkout.get("id") else None,
        authorization_data={
            "payment_reference": checkout.get("payment_reference"),
            "expires_at": checkout.get("expires_at"),
            # Only the simulator sets this; it needs somewhere to send the customer
            # afterwards, which the real gateway holds on its own side.
            "redirect_url": checkout.get("redirect_url"),
        },
    )
    db.add(transaction)
    db.commit()

    record_user_event(
        db,
        user_id=str(current_user.id),
        event_type=CHECKOUT_STARTED,
        action="commerce.checkout_started",
        entity_type="order",
        entity_id=str(order.id),
        metadata={
            "order_number": order.order_number,
            "payment_type": payload.payment_type,
            "amount": order.total_amount,
        },
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    record_user_event(
        db,
        user_id=str(current_user.id),
        event_type=PAYMENT_ATTEMPT,
        action="commerce.payment_attempt",
        entity_type="payment_transaction",
        entity_id=reference,
        metadata={
            "order_id": str(order.id),
            "provider": "kutanapay",
            "amount": order.total_amount,
        },
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )

    return CheckoutSessionRead(
        order_id=order.id,
        order_number=order.order_number,
        reference=reference,
        authorization_url=checkout["checkout_url"],
        access_code=None,
        amount=order.total_amount,
        currency=settings.kutanapay_currency,
        payment_status=order.payment_status,
    )


def _kutanapay_checkout_id(transaction: PaymentTransaction) -> str | None:
    if transaction.provider_transaction_id:
        return transaction.provider_transaction_id
    data = transaction.authorization_data
    if isinstance(data, dict):
        return data.get("payment_reference")
    return None


def _verify_kutanapay_payment(
    db: Session,
    transaction: PaymentTransaction,
) -> PaymentVerificationRead:
    """Ask KutanaPay what happened, and decide from the answer alone.

    Shared by the webhook and by the app's own verify call, so a payment is
    judged the same way whichever arrives first -- and they routinely race.
    """
    order = transaction.order
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't load the order tied to this payment.",
        )

    checkout_id = _kutanapay_checkout_id(transaction)
    if not checkout_id:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="This payment has no provider reference to check.",
        )

    payload = kutanapay_get_checkout(checkout_id)
    gateway_status = kutanapay_normalize_status(payload.get("status"))
    now = datetime.now(UTC)
    order = _lock_order(db, order)
    if order.payment_status in SETTLED_PAYMENT_STATUSES:
        return _already_settled(db, order, transaction)
    transaction.raw_response = payload
    transaction.last_checked_at = now

    if gateway_status != "paid":
        _mark_payment_as_unsuccessful(
            order,
            transaction,
            provider_status=gateway_status,
            gateway_response=_format_gateway_response(payload.get("status")),
            now=now,
        )
        if order.payment_status in {"failed", "cancelled"}:
            _release_agreements(db, order)
        db.commit()
        db.refresh(order)
        return _serialize_payment_verification(
            order,
            transaction,
            provider_status=gateway_status,
            message=_unsuccessful_payment_message(
                payment_status=transaction.status,
                gateway_response=_format_gateway_response(payload.get("status")),
            ),
        )

    # Paid according to KutanaPay -- now confirm it paid what the order costs.
    # The signature on the webhook proves who sent the message, not that the
    # amount matches, and the status endpoint is simply an external system. So
    # the comparison against our own stored subunit total stays.
    paid_subunit = kutanapay_parse_amount_to_subunit(payload.get("amount"))
    if paid_subunit is None or paid_subunit != transaction.amount_subunit:
        first_time = transaction.status != "failed"
        transaction.status = "failed"
        transaction.gateway_response = "Transaction amount mismatch."
        transaction.verified_at = now
        order.payment_status = "failed"
        _release_agreements(db, order)
        db.commit()
        db.refresh(order)
        if first_time:
            _tell_finance_of_a_wrong_amount(db, order, transaction, paid_subunit, transaction.currency)
        return _serialize_payment_verification(
            order,
            transaction,
            provider_status="failed",
            message="Payment verification failed because the amount did not match the order.",
        )

    provider_payload = {
        **payload,
        # Deliberately the checkout id, not payment_reference: the webhook
        # finds this row by provider_transaction_id, and a retry arriving after
        # settlement must still match.
        "id": checkout_id,
        "gateway_response": _format_gateway_response(payload.get("status")),
        # KutanaPay does not report a processor fee on the checkout record, so
        # the ledger records zero rather than inventing a number.
        "fees": 0,
        "paid_at": payload.get("paid_at"),
        "authorization": None,
    }
    return _apply_successful_payment(db, transaction, provider_payload)


def handle_kutanapay_webhook(
    db: Session,
    *,
    raw_body: bytes,
    signature: str | None,
    event_type: str | None,
) -> dict[str, str]:
    """Handle a signed KutanaPay webhook.

    The signature is checked against the raw bytes before the body is parsed --
    re-serialising parsed JSON changes key order and whitespace and the HMAC
    then never matches.

    Even with a valid signature the event is treated as a prompt rather than as
    truth: the handler re-reads the checkout from the API and compares the
    amount. A signature establishes who sent the message, not that acting on it
    is safe.
    """
    if not verify_kutanapay_signature(raw_body, signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid KutanaPay webhook signature.",
        )

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed webhook payload.",
        ) from exc

    data = event.get("data") if isinstance(event.get("data"), dict) else {}
    checkout_id = data.get("checkout_id") or data.get("id")
    if not checkout_id:
        # Acknowledged rather than rejected: an event we cannot act on is not a
        # delivery failure, and a non-2xx would make KutanaPay retry forever.
        return {"status": "ignored"}

    transaction = db.scalar(
        select(PaymentTransaction).where(
            PaymentTransaction.provider == "kutanapay",
            PaymentTransaction.provider_transaction_id == str(checkout_id),
        )
    )
    if transaction is None:
        return {"status": "unknown"}

    # Already settled. KutanaPay retries deliveries and sends an idempotency
    # key for exactly this case; re-verifying a paid transaction would be
    # harmless but pointless.
    if transaction.status == "success":
        return {"status": "success"}

    # Service bookings settle differently from orders: the money is held
    # rather than released, and there is no order to activate. Routed here
    # because the order verifier requires a transaction.order and would
    # otherwise 500, making KutanaPay retry this delivery forever.
    if transaction.booking_id is not None:
        from app.controllers.booking_payment_controller import verify_booking_payment

        outcome = verify_booking_payment(db, transaction)
        return {"status": outcome["payment_status"], "event": event_type or ""}

    result = _verify_kutanapay_payment(db, transaction)
    return {"status": result.payment_status, "event": event_type or ""}
