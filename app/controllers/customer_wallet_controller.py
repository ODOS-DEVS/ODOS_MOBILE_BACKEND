from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, selectinload

from app.controllers.finance_controller import record_payment_collection
from app.controllers.notification_controller import create_notification_event
from app.controllers.order_controller import (
    _broadcast_order_realtime,
    _dispatch_order_push,
    _dispatch_vendor_new_order_alerts,
    activate_order_after_payment,
    prepare_order_for_checkout,
)
from app.core.config import settings
from app.core.return_urls import client_return_url
from app.models import (
    CustomerWallet,
    CustomerWalletTopUp,
    CustomerWalletTransaction,
    Order,
    OrderRefund,
    ReturnRequest,
    User,
)
from app.schemas.customer_wallet import (
    CustomerWalletRead,
    CustomerWalletTopUpCreate,
    CustomerWalletTopUpSessionRead,
    CustomerWalletTopUpVerificationRead,
    CustomerWalletTransactionRead,
    WalletCheckoutCreate,
    WalletCheckoutRead,
)
from app.schemas.order import OrderRead
from app.services import wallet_idempotency
from app.services.finance_math import amount_to_subunit, round_money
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
from app.services.money_text import cedis
from app.services.paystack_service import initialize_transaction, verify_transaction
from app.services.push_service import build_push_data, send_expo_push_notification
from app.services.sms_service import send_wallet_topup_confirmation_sms

logger = logging.getLogger(__name__)


def _topup_payment_label(topup: CustomerWalletTopUp) -> str | None:
    metadata = (topup.raw_response or {}).get("metadata")
    if not isinstance(metadata, dict):
        return None
    label = metadata.get("payment_label")
    return str(label).strip() if label else None


def _dispatch_wallet_topup_notifications(
    db: Session,
    *,
    user: User,
    topup: CustomerWalletTopUp,
    wallet: CustomerWallet,
) -> None:
    amount = round_money(topup.amount_subunit / 100)
    balance_after = round_money(wallet.available_balance)
    payment_label = _topup_payment_label(topup)

    event = create_notification_event(
        db,
        user,
        kind="wallet_topup",
        title="Wallet topped up",
        body=(
            f"{wallet.currency} {amount:.2f} was added to your ODOS wallet. "
            f"New balance: {wallet.currency} {balance_after:.2f}."
        ),
        icon="wallet-outline",
        accent="success",
        action_label="View wallet",
        route_type="customer_wallet",
        route_target_id=str(wallet.id),
    )

    db.flush()

    try:
        send_expo_push_notification(
            user=user,
            title="Wallet topped up",
            body=f"{wallet.currency} {amount:.2f} added. Your balance is {wallet.currency} {balance_after:.2f}.",
            data=build_push_data(
                push_type="wallet_topup",
                route_type="customer_wallet",
                route_target_id=str(wallet.id),
                notification_event=event,
                extra={
                    "amount": amount,
                    "currency": wallet.currency,
                    "balanceAfter": balance_after,
                },
            ),
        )
    except Exception:
        logger.exception("Failed to send wallet top-up push for user %s", user.id)

    if user.phone_verified and user.phone_number:
        try:
            send_wallet_topup_confirmation_sms(
                phone_number=user.phone_number,
                amount=amount,
                currency=wallet.currency,
                balance_after=balance_after,
                payment_label=payment_label,
            )
        except Exception:
            logger.exception(
                "Failed to send wallet top-up SMS for user %s topup %s",
                user.id,
                topup.id,
            )


def _preferred_channel(payment_type: str | None) -> list[str] | None:
    if not payment_type:
        return None
    normalized = payment_type.strip().lower()
    if normalized == "card":
        return ["card"]
    if normalized in {"momo", "mobile_money"}:
        return ["mobile_money"]
    return None


def _append_query_params(url: str, **params: str | None) -> str:
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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


def get_or_create_customer_wallet(db: Session, user_id: uuid.UUID) -> CustomerWallet:
    wallet = db.scalar(select(CustomerWallet).where(CustomerWallet.user_id == user_id))
    return wallet or get_or_create_customer_wallet_for_update(db, user_id)


def get_or_create_customer_wallet_for_update(
    db: Session,
    user_id: uuid.UUID,
) -> CustomerWallet:
    # Flushed first, because reading the row again would drop unsaved changes.
    db.flush()
    lock = (
        select(CustomerWallet)
        .where(CustomerWallet.user_id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    wallet = db.scalar(lock)
    if wallet:
        return wallet
    # Two first requests can both find nothing. Whichever row lands is the wallet.
    db.execute(
        pg_insert(CustomerWallet)
        .values(id=uuid.uuid4(), user_id=user_id, currency="GHS")
        .on_conflict_do_nothing(index_elements=["user_id"])
    )
    return db.scalar(lock)


def credit_customer_wallet_for_order_refund(
    db: Session,
    refund: OrderRefund,
) -> CustomerWalletTransaction | None:
    """Pay an order refund into the shopper's ODOS wallet.

    The cancellation sibling of credit_customer_wallet_for_return. A cancelled paid
    order creates an OrderRefund, and until now the money only moved when an admin
    made a transfer by hand and typed its reference in — KutanaPay exposes no refund
    endpoint, so that was the only way.

    Paying into the wallet is a transfer ODOS can actually perform, which makes it
    both faster for the shopper and self-evidencing: the returned transaction is the
    proof the money moved, so no reference has to be taken on trust.

    Returns the transaction, or None when there is nothing to pay.
    """
    order = db.get(Order, refund.order_id)
    user = order.user if order else None
    if not user:
        return None

    amount = round_money(float(refund.amount or 0))
    if amount <= 0:
        return None

    # The refund row is locked and status-guarded by the caller, so a double credit
    # should be impossible. This is the same belt-and-braces the return path keeps:
    # money is the one place worth checking twice.
    # Lock, then look (D22): a credit committed by a request we waited on is
    # visible after the wallet lock. The unique key is the floor under it.
    wallet = get_or_create_customer_wallet_for_update(db, user.id)
    key = wallet_idempotency.order_refund(refund.id)
    already = db.scalar(
        select(CustomerWalletTransaction.id).where(
            (CustomerWalletTransaction.idempotency_key == key)
            | (
                (CustomerWalletTransaction.kind == "credit_order_refund")
                # as_string, not astext: metadata_json is JSON rather than JSONB, and astext
                # is a JSONB-only operator that raises AttributeError before any SQL runs.
                & (CustomerWalletTransaction.metadata_json["order_refund_id"].as_string() == str(refund.id))
            )
        )
    )
    if already:
        return None
    wallet.available_balance = round_money(wallet.available_balance + amount)
    wallet.lifetime_refunds = round_money(wallet.lifetime_refunds + amount)

    transaction = CustomerWalletTransaction(
        wallet_id=wallet.id,
        user_id=user.id,
        order_id=order.id,
        kind="credit_order_refund",
        idempotency_key=key,
        title=f"Refund for order {order.order_number}",
        amount=amount,
        balance_after=wallet.available_balance,
        metadata_json={"order_refund_id": str(refund.id), "refund_reference": refund.reference},
    )
    db.add(transaction)
    db.flush()

    refund_event = create_notification_event(
        db,
        user,
        kind="wallet_refund",
        title="Refund added to your wallet",
        body=f"{cedis(amount)} for order {order.order_number} is now in your ODOS wallet.",
        icon="wallet-outline",
        accent="success",
        action_label="View wallet",
        route_type="customer_wallet",
        route_target_id=str(wallet.id),
    )
    try:
        send_expo_push_notification(
            user=user,
            title="Refund added to your wallet",
            body=f"{cedis(amount)} is now in your ODOS wallet.",
            data=build_push_data(
                push_type="wallet_refund",
                route_type="customer_wallet",
                route_target_id=str(wallet.id),
                notification_event=refund_event,
            ),
        )
    except Exception:
        # The money has already moved. A push that will not send is not worth
        # unwinding a credit for.
        logger.exception("Failed to push wallet refund notice for refund %s", refund.id)

    return transaction


def credit_customer_wallet_for_return(
    db: Session,
    request: ReturnRequest,
) -> CustomerWallet | None:
    if request.status != "refunded":
        return None

    order = request.order
    order_item = request.order_item
    user = order.user if order else None
    if not user or not order_item:
        return None

    refund_amount = round_money(request.refund_amount or 0)
    if refund_amount <= 0:
        return None

    # Lock, then look (D22).
    wallet = get_or_create_customer_wallet_for_update(db, user.id)
    key = wallet_idempotency.return_credit(request.id)
    existing_transaction = db.scalar(
        select(CustomerWalletTransaction.id).where(
            (CustomerWalletTransaction.idempotency_key == key)
            | (
                (CustomerWalletTransaction.return_request_id == request.id)
                & (CustomerWalletTransaction.kind == "credit_return")
            )
        )
    )
    if existing_transaction:
        return wallet
    wallet.available_balance = round_money(wallet.available_balance + refund_amount)
    wallet.lifetime_refunds = round_money(wallet.lifetime_refunds + refund_amount)

    db.add(
        CustomerWalletTransaction(
            wallet_id=wallet.id,
            user_id=user.id,
            order_id=order.id,
            return_request_id=request.id,
            kind="credit_return",
            idempotency_key=key,
            title=f"Refund for {order_item.title}",
            amount=refund_amount,
            balance_after=wallet.available_balance,
            metadata_json={"return_request_id": str(request.id)},
        )
    )

    refund_event = create_notification_event(
        db,
        user,
        kind="wallet_refund",
        title="Refund added to your wallet",
        body=f"{cedis(refund_amount)} from your return is now in your ODOS wallet.",
        icon="wallet-outline",
        accent="success",
        action_label="View wallet",
        route_type="customer_wallet",
        route_target_id=str(wallet.id),
    )
    try:
        send_expo_push_notification(
            user=user,
            title="Refund added to your wallet",
            body=f"{cedis(refund_amount)} is now in your ODOS wallet.",
            data=build_push_data(
                push_type="wallet_refund",
                route_type="customer_wallet",
                route_target_id=str(wallet.id),
                notification_event=refund_event,
                extra={
                    "amount": refund_amount,
                    "currency": wallet.currency,
                    "orderId": str(order.id),
                },
            ),
        )
    except Exception:
        logger.exception("Failed to send wallet refund push for user %s", user.id)
    return wallet


# Delivery delays no longer pay the customer anything.
#
# An automatic GHS 5 wallet credit used to fire the first time an order
# breached its stage SLA. It was removed deliberately: it paid out on an
# internal operational metric with no cap and no human review, so a single bad
# dispatch day, or an SLA threshold being tuned down, turned straight into
# uncontrolled spend — and a customer who was still served on time could be
# paid for a delay they never experienced.
#
# Late orders now raise an admin alert only (see delivery_ops_monitor_service),
# which is also what marks a breach as already handled. Historical
# "credit_delivery_delay" transactions are intentionally left in place: they
# were real money that real customers received, and the wallet ledger is an
# audit trail, not a mutable view.

#: How many transactions the wallet response carries. The client reveals them
#: a page at a time; this is the ceiling on what it can reveal.
RECENT_TRANSACTION_LIMIT = 25


def _recent_transactions(db: Session, wallet: CustomerWallet) -> list[CustomerWalletTransaction]:
    """The newest transactions for a wallet, ordered and limited in SQL.

    Previously this read `wallet.transactions` -- the whole relationship --
    sorted it in Python and kept 25. That loads every transaction a customer
    has ever had in order to show two dozen: fine for a new account, and
    quietly worse every time they spend. Postgres can do the ordering and the
    limit, so it should.
    """
    return list(
        db.scalars(
            select(CustomerWalletTransaction)
            .where(CustomerWalletTransaction.wallet_id == wallet.id)
            .order_by(CustomerWalletTransaction.created_at.desc())
            .limit(RECENT_TRANSACTION_LIMIT)
        ).all()
    )


def _serialize_wallet(
    wallet: CustomerWallet,
    recent_transactions: list[CustomerWalletTransaction] | None = None,
) -> CustomerWalletRead:
    # Callers that already hold the wallet's transactions (a freshly created
    # one, or a topup flow that just wrote a row) pass None and fall back to
    # the relationship, which is cheap in exactly those cases.
    if recent_transactions is None:
        recent_transactions = sorted(
            wallet.transactions,
            key=lambda transaction: transaction.created_at,
            reverse=True,
        )[:RECENT_TRANSACTION_LIMIT]
    return CustomerWalletRead(
        id=wallet.id,
        user_id=wallet.user_id,
        currency=wallet.currency,
        available_balance=round_money(wallet.available_balance),
        lifetime_topups=round_money(wallet.lifetime_topups),
        lifetime_spend=round_money(wallet.lifetime_spend),
        lifetime_refunds=round_money(wallet.lifetime_refunds),
        recent_transactions=[
            CustomerWalletTransactionRead(
                id=tx.id,
                kind=tx.kind,
                title=tx.title,
                amount=round_money(tx.amount),
                balance_after=round_money(tx.balance_after),
                order_id=tx.order_id,
                topup_id=tx.topup_id,
                created_at=tx.created_at,
            )
            for tx in recent_transactions
        ],
    )


def fetch_customer_wallet(db: Session, current_user: User) -> CustomerWalletRead:
    # No selectinload of transactions: this endpoint needs the newest 25, not
    # the customer's entire history, and that is a separate bounded query.
    wallet = db.scalar(
        select(CustomerWallet).where(CustomerWallet.user_id == current_user.id)
    )
    if not wallet:
        get_or_create_customer_wallet(db, current_user.id)
        db.commit()
        wallet = db.scalar(
            select(CustomerWallet).where(CustomerWallet.user_id == current_user.id)
        )
    if not wallet:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't prepare your wallet.",
        )
    return _serialize_wallet(wallet, _recent_transactions(db, wallet))


def initialize_wallet_topup(
    db: Session,
    request: Request,
    current_user: User,
    payload: CustomerWalletTopUpCreate,
) -> CustomerWalletTopUpSessionRead:
    # Refused before anything is written or any gateway is called. A top-up
    # taken on a TEST Paystack key still credits a real, spendable balance --
    # their test cards are public, so this would be free money that buys real
    # goods from real vendors. Fails closed: an unrecognised key is not live.
    if not settings.wallet_topups_are_allowed:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Wallet top-ups are temporarily unavailable. Please pay for your order directly.",
        )
    amount = round_money(payload.amount)
    if amount <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Top up amount must be greater than 0.",
        )
    wallet = get_or_create_customer_wallet(db, current_user.id)

    # KutanaPay is the collections provider, so it takes the top-up whenever it
    # is live. Paystack stays the fallback on the same live-only terms.
    if settings.wallet_topup_provider == "kutanapay":
        return _initialize_kutanapay_topup(db, current_user, wallet, payload, amount)

    reference = f"odos-wallet-{uuid.uuid4().hex}"
    callback_url = _append_query_params(
        client_return_url(payload.callback_url, "odosmobileexpo://wallet/topup-return"),
        reference=reference,
    )
    cancel_url = _append_query_params(
        client_return_url(
            payload.cancel_url or payload.callback_url, "odosmobileexpo://wallet/topup-return"
        ),
        reference=reference,
        cancelled="1",
    )
    paystack_callback_url = _append_query_params(
        str(request.url_for("paystack_checkout_redirect")),
        return_url=callback_url,
    )
    paystack_cancel_url = _append_query_params(
        str(request.url_for("paystack_checkout_redirect")),
        return_url=cancel_url,
    )
    metadata = {
        "wallet_id": str(wallet.id),
        "user_id": str(current_user.id),
        "kind": "customer_wallet_topup",
        "payment_type": payload.payment_type,
        "payment_label": payload.payment_label,
        "payment_network": payload.payment_network,
        "payment_phone": payload.payment_phone,
        "payment_last4": payload.payment_last4,
    }
    preferred_channels = _preferred_channel(payload.payment_type)
    try:
        paystack_response = initialize_transaction(
            email=current_user.email,
            amount_subunit=amount_to_subunit(amount),
            reference=reference,
            callback_url=paystack_callback_url,
            cancel_url=paystack_cancel_url,
            currency=wallet.currency,
            channels=preferred_channels,
            metadata=metadata,
        )
    except HTTPException as exc:
        # Some Paystack setups reject certain channels (for example mobile money),
        # so we retry without restriction instead of blocking the top-up flow.
        if preferred_channels and exc.status_code == status.HTTP_502_BAD_GATEWAY:
            paystack_response = initialize_transaction(
                email=current_user.email,
                amount_subunit=amount_to_subunit(amount),
                reference=reference,
                callback_url=paystack_callback_url,
                cancel_url=paystack_cancel_url,
                currency=wallet.currency,
                channels=None,
                metadata=metadata,
            )
        else:
            raise
    response_data = paystack_response.get("data", {})
    topup = CustomerWalletTopUp(
        wallet_id=wallet.id,
        user_id=current_user.id,
        provider="paystack",
        reference=reference,
        access_code=response_data.get("access_code"),
        authorization_url=response_data.get("authorization_url"),
        amount_subunit=amount_to_subunit(amount),
        currency=wallet.currency,
        status="pending",
        raw_response={"metadata": metadata},
    )
    db.add(topup)
    db.commit()
    return CustomerWalletTopUpSessionRead(
        reference=reference,
        authorization_url=response_data["authorization_url"],
        access_code=response_data["access_code"],
        amount=amount,
        currency=wallet.currency,
        status="pending",
    )


def _initialize_kutanapay_topup(
    db: Session,
    current_user: User,
    wallet: CustomerWallet,
    payload: CustomerWalletTopUpCreate,
    amount: float,
) -> CustomerWalletTopUpSessionRead:
    """Open a KutanaPay checkout for a wallet top-up.

    KutanaPay has no concept of a return URL, so there is nothing to hand it:
    the client polls `POST /wallet/customer/topups/{reference}/verify` when the
    shopper comes back, which is the same way the Paystack path settles.
    """
    ensure_kutanapay_configured()
    reference = generate_kutanapay_reference()

    # Same as the order path: the client names where it wants the shopper
    # back, and the reference travels with them so the wallet knows which
    # top-up to confirm.
    redirect_url = _append_query_params(
        client_return_url(payload.callback_url, "odosmobileexpo://wallet/topup-return"),
        reference=reference,
        kind="topup",
    )

    checkout = kutanapay_create_checkout(
        # Cedis, not pesewas -- the ledger below stores subunits, so the two
        # are converted separately.
        amount=amount,
        reference=reference,
        customer_email=current_user.email,
        customer_name=current_user.full_name,
        # The number the shopper picked for this top-up, not their profile one:
        # KutanaPay infers the mobile money network from it, so the wrong
        # number routes the charge to the wrong network and it never arrives.
        customer_phone=payload.payment_phone or current_user.phone_number,
        description="ODOS wallet top up",
        redirect_url=redirect_url,
    )

    metadata = {
        "wallet_id": str(wallet.id),
        "user_id": str(current_user.id),
        "kind": "customer_wallet_topup",
        "payment_type": payload.payment_type,
        "payment_label": payload.payment_label,
        "payment_network": payload.payment_network,
        "payment_phone": payload.payment_phone,
        "payment_last4": payload.payment_last4,
    }

    topup = CustomerWalletTopUp(
        wallet_id=wallet.id,
        user_id=current_user.id,
        provider="kutanapay",
        reference=reference,
        access_code=None,
        authorization_url=checkout["checkout_url"],
        amount_subunit=amount_to_subunit(amount),
        currency=wallet.currency,
        status="pending",
        # The gateway's own id, which the status call is keyed on -- not our
        # `reference`. Reconciliation cannot find the checkout without it.
        provider_transaction_id=str(checkout["id"]) if checkout.get("id") else None,
        raw_response={"metadata": metadata},
    )
    db.add(topup)
    db.commit()

    return CustomerWalletTopUpSessionRead(
        reference=reference,
        authorization_url=checkout["checkout_url"],
        access_code=None,
        amount=amount,
        currency=wallet.currency,
        status="pending",
    )


def verify_wallet_topup(
    db: Session,
    current_user: User,
    reference: str,
) -> CustomerWalletTopUpVerificationRead:
    topup = db.scalar(
        select(CustomerWalletTopUp)
        .options(selectinload(CustomerWalletTopUp.wallet).selectinload(CustomerWallet.transactions))
        .where(
            CustomerWalletTopUp.reference == reference,
            CustomerWalletTopUp.user_id == current_user.id,
        )
    )
    if not topup or not topup.wallet:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That top up session was not found.",
        )
    topup_status = _reconcile_wallet_topup(db, topup)
    refreshed_wallet = db.scalar(
        select(CustomerWallet)
        .options(selectinload(CustomerWallet.transactions))
        .where(CustomerWallet.id == topup.wallet_id)
    )
    if not refreshed_wallet:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Top up was processed but wallet reload failed.",
        )
    if topup_status == "paid":
        message = "Wallet funded successfully."
    elif topup_status == "cancelled":
        message = "Top-up was cancelled before completion."
    elif topup_status == "pending":
        message = "We're still waiting for payment confirmation."
    else:
        message = "Top-up was not successful."
    return CustomerWalletTopUpVerificationRead(
        reference=reference,
        status=topup_status,
        message=message,
        amount=round_money(topup.amount_subunit / 100),
        currency=topup.currency,
        payment_label=(topup.raw_response or {}).get("metadata", {}).get("payment_label")
        if isinstance((topup.raw_response or {}).get("metadata"), dict)
        else None,
        payment_type=(topup.raw_response or {}).get("metadata", {}).get("payment_type")
        if isinstance((topup.raw_response or {}).get("metadata"), dict)
        else None,
        wallet=_serialize_wallet(refreshed_wallet),
    )


def _reconcile_wallet_topup(db: Session, topup: CustomerWalletTopUp) -> str:
    """Ask whoever took the money what happened.

    Dispatches on the provider recorded when the session was created: sending a
    KutanaPay reference to Paystack's verify endpoint returns "transaction not
    found", which would read as a failure rather than as the wrong question.
    """
    if topup.provider == "kutanapay":
        return _reconcile_kutanapay_topup(db, topup)
    return _reconcile_paystack_topup(db, topup)


def _lock_topup(db: Session, topup: CustomerWalletTopUp) -> bool:
    """Hold the top-up and read it again. True when it is still open.

    The webhook and the shopper's own check arrive together. The second waits
    here, and then finds the money already added.
    """
    db.refresh(topup, with_for_update=True)
    if topup.status == "paid":
        db.commit()
        return False
    return True


def _credit_wallet_for_topup(db: Session, topup: CustomerWalletTopUp, now: datetime) -> str:
    """Move a confirmed top-up into the balance. The caller holds the top-up (`_lock_topup`)."""
    wallet = get_or_create_customer_wallet_for_update(db, topup.user_id)
    if db.scalar(
        select(CustomerWalletTransaction.id).where(
            CustomerWalletTransaction.topup_id == topup.id, CustomerWalletTransaction.kind == "topup"
        )
    ):
        # Credited before, then marked unpaid by a later check that got a different answer.
        topup.status = "paid"
        db.commit()
        return topup.status
    wallet.available_balance = round_money(wallet.available_balance + (topup.amount_subunit / 100))
    wallet.lifetime_topups = round_money(wallet.lifetime_topups + (topup.amount_subunit / 100))
    topup.status = "paid"
    topup.paid_at = now
    db.add(
        CustomerWalletTransaction(
            wallet_id=wallet.id,
            user_id=wallet.user_id,
            topup_id=topup.id,
            kind="topup",
            title="Wallet top up",
            amount=topup.amount_subunit / 100,
            balance_after=wallet.available_balance,
        )
    )

    user = db.get(User, topup.user_id)
    if user:
        _dispatch_wallet_topup_notifications(db, user=user, topup=topup, wallet=wallet)

    db.commit()
    return topup.status


def _reconcile_kutanapay_topup(db: Session, topup: CustomerWalletTopUp) -> str:
    """KutanaPay is keyed on its own checkout id, not on our reference."""
    checkout_id = (topup.provider_transaction_id or "").strip()
    if not checkout_id:
        topup.status = "failed"
        db.commit()
        return topup.status

    payload = kutanapay_get_checkout(checkout_id)
    if not _lock_topup(db, topup):
        return topup.status
    now = datetime.now(UTC)
    gateway_status = kutanapay_normalize_status(payload.get("status"))
    # Its own metadata stays: that is where the wallet screen reads how it was paid.
    topup.raw_response = {**payload, "metadata": (topup.raw_response or {}).get("metadata")}
    topup.verified_at = now
    topup.gateway_response = str(payload.get("status") or "")

    if gateway_status != "paid":
        topup.status = "cancelled" if gateway_status in {"cancelled", "abandoned", "expired"} else "pending"
        db.commit()
        return topup.status

    # Trust the gateway's own figure over anything the client sent: a mismatch
    # means this is not the payment we opened, so it must not credit a balance.
    amount_subunit = kutanapay_parse_amount_to_subunit(payload.get("amount"))
    if amount_subunit is None or amount_subunit != topup.amount_subunit:
        topup.status = "failed"
        db.commit()
        return topup.status

    return _credit_wallet_for_topup(db, topup, now)


def _reconcile_paystack_topup(db: Session, topup: CustomerWalletTopUp) -> str:
    verification_response = verify_transaction(topup.reference)
    provider_payload = verification_response.get("data", {})
    provider_status = str(provider_payload.get("status") or "").strip().lower()
    amount_subunit = int(provider_payload.get("amount") or 0)
    currency = str(provider_payload.get("currency") or topup.currency).upper()
    if not _lock_topup(db, topup):
        return topup.status
    now = datetime.now(UTC)

    previous_raw = topup.raw_response if isinstance(topup.raw_response, dict) else {}
    previous_metadata = previous_raw.get("metadata")
    provider_metadata = provider_payload.get("metadata")
    if isinstance(previous_metadata, dict):
        merged_metadata = (
            {**previous_metadata, **provider_metadata}
            if isinstance(provider_metadata, dict)
            else previous_metadata
        )
        topup.raw_response = {**provider_payload, "metadata": merged_metadata}
    else:
        topup.raw_response = provider_payload
    topup.verified_at = now
    topup.gateway_response = provider_payload.get("gateway_response")
    topup.provider_transaction_id = (
        str(provider_payload.get("id")) if provider_payload.get("id") is not None else None
    )
    if amount_subunit != topup.amount_subunit or currency != topup.currency:
        topup.status = "failed"
        db.commit()
        return topup.status
    if provider_status != "success":
        topup.status = "cancelled" if provider_status in {"abandoned", "cancelled"} else "pending"
        db.commit()
        return topup.status

    return _credit_wallet_for_topup(db, topup, now)


def reconcile_wallet_topup_by_reference(db: Session, reference: str) -> uuid.UUID | None:
    topup = db.scalar(
        select(CustomerWalletTopUp)
        .options(selectinload(CustomerWalletTopUp.wallet))
        .where(CustomerWalletTopUp.reference == reference)
    )
    if not topup:
        return None
    _reconcile_wallet_topup(db, topup)
    return topup.user_id


def create_wallet_checkout(
    db: Session,
    current_user: User,
    payload: WalletCheckoutCreate,
) -> WalletCheckoutRead:
    wallet = get_or_create_customer_wallet_for_update(db, current_user.id)
    order = prepare_order_for_checkout(
        db,
        current_user,
        payload,
        payment_provider="wallet",
        payment_reference=f"wallet-{uuid.uuid4().hex}",
    )
    # Read again under the lock: the balance checked has to be the balance spent.
    wallet = get_or_create_customer_wallet_for_update(db, current_user.id)
    order_total = round_money(order.total_amount)
    if wallet.available_balance < order_total:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Insufficient wallet balance for this order.",
        )
    wallet.available_balance = round_money(wallet.available_balance - order_total)
    wallet.lifetime_spend = round_money(wallet.lifetime_spend + order_total)
    wallet_balance_after = round_money(wallet.available_balance)
    placed_event = activate_order_after_payment(
        db,
        current_user,
        order,
        wallet_balance_after=wallet_balance_after,
    )
    order.payment_type = "wallet"
    order.payment_label = payload.payment_label or "Wallet"
    order.payment_provider = "wallet"
    db.add(
        CustomerWalletTransaction(
            wallet_id=wallet.id,
            user_id=current_user.id,
            order_id=order.id,
            kind="debit_order",
            title=f"Order #{order.order_number} payment",
            amount=-order_total,
            balance_after=wallet.available_balance,
        )
    )
    record_payment_collection(db, order)
    db.commit()
    db.refresh(order)
    _dispatch_order_push(
        user=current_user,
        title="Order placed successfully",
        body=f"Order #{order.order_number} is paid. We’ll let you know when the seller accepts it.",
        order=order,
        notification_event=placed_event,
    )
    db.commit()
    db.refresh(order)
    _broadcast_order_realtime(db, order)
    _dispatch_vendor_new_order_alerts(db, order)
    db.commit()
    db.refresh(order)
    return read_wallet_checkout(db, current_user, order)


def read_wallet_checkout(db: Session, current_user: User, order: Order) -> WalletCheckoutRead:
    wallet = get_or_create_customer_wallet(db, current_user.id)
    return WalletCheckoutRead(
        order=OrderRead.model_validate(order),
        wallet_balance_after=round_money(wallet.available_balance),
        message="Order paid successfully using your wallet.",
    )
