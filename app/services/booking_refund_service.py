"""Giving a booking's money back when the booking does not go ahead (D15).

BIZ-029: a paid booking that ended `cancelled` (the customer, the provider or
an admin dispute ruling) kept the money. Nothing opened a refund; the escrow
held the payment as provider liability forever.

BIZ-030: a payment that landed after the booking had been cancelled or had
expired confirmed nothing, but was kept just the same.

Both now come here. The whole amount paid goes back into the customer's ODOS
wallet. KutanaPay has no refund endpoint, and a wallet credit is a transfer
ODOS can make and prove at once, as it already does for order refunds. The
treasury reverses the provider liability and commission that the payment
booked. Before release the escrow means the provider was never paid, so no
cancellation policy has anything to keep back. Once earnings are released
the money is the provider's, and a refund is a dispute matter, not this one.

Idempotent: a booking already marked refunded, or one whose wallet credit
exists, is left alone. Never commits; the caller owns the transaction.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.service import Booking
from app.services import wallet_idempotency
from app.services.money_text import cedis

logger = logging.getLogger(__name__)

WALLET_KIND = "credit_booking_refund"


def _round(value: float) -> float:
    return round(float(value or 0) + 0.0, 2)


def policy_refund_share(booking: Booking, service, *, now=None) -> float:
    """The share of the payment a customer cancellation returns (D23).

    1.0 (a full refund) unless the service has structured cancellation terms
    and the customer cancelled inside the notice window, in which case the
    provider keeps `cancellation_fee_percent`. Without a start time there is
    no window to be inside, so the refund is full.
    """
    from datetime import UTC, datetime

    if service is None:
        return 1.0
    free_hours = getattr(service, "cancellation_free_hours", None)
    fee_percent = getattr(service, "cancellation_fee_percent", None)
    if free_hours is None or fee_percent is None or fee_percent <= 0:
        return 1.0
    start = booking.scheduled_start_at
    if start is None:
        return 1.0
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    moment = now or datetime.now(UTC)
    if (start - moment).total_seconds() >= free_hours * 3600:
        return 1.0
    return max(0.0, min(1.0, 1 - fee_percent / 100))


def refund_booking_to_wallet(
    db: Session, booking: Booking, *, reason: str, share: float = 1.0
) -> float:
    """Return what was paid for `booking` to the customer's wallet. Returns the amount.

    `share` below 1 is a policy-sized refund (D23): the customer gets that
    share back and the provider is paid the rest as a cancellation fee.
    """
    from app.controllers.customer_wallet_controller import get_or_create_customer_wallet_for_update
    from app.models import CustomerWalletTransaction, PaymentTransaction, User

    amount = _round(booking.amount_paid)
    if amount <= 0 or booking.payment_status in ("refunded", "partially_refunded"):
        return 0.0

    # Exactly once (D22, BIZ-040). Five parallel cancels each saw an unrefunded
    # booking and each credited the wallet. Take the booking row lock (a no-op
    # when the caller already holds it) and re-read the refund state the
    # database has, not this session's copy.
    current = db.execute(
        select(Booking.payment_status).where(Booking.id == booking.id).with_for_update()
    ).scalar_one_or_none()
    if current in ("refunded", "partially_refunded"):
        booking.payment_status = current
        return 0.0
    if booking.earnings_released_at is not None:
        logger.warning(
            "Booking %s cancelled after its earnings were released; refund left to the services desk.",
            booking.booking_number,
        )
        return 0.0

    customer = db.get(User, booking.customer_user_id)
    if customer is None:
        return 0.0

    paid = amount
    share = max(0.0, min(1.0, float(share)))
    amount = _round(paid * share)
    kept = _round(paid - amount)

    # Checked after the wallet lock, so a credit committed by a request we
    # waited on is visible; the unique key is the floor under both locks.
    if amount <= 0:
        # The terms keep the whole payment: nothing to return, all of it is
        # the provider's cancellation fee.
        _pay_cancellation_fee(db, booking, kept=kept, paid=paid)
        return 0.0

    wallet = get_or_create_customer_wallet_for_update(db, customer.id)
    key = wallet_idempotency.booking_refund(booking.id)
    already = db.scalar(
        select(CustomerWalletTransaction.id).where(
            (CustomerWalletTransaction.idempotency_key == key)
            | (
                (CustomerWalletTransaction.kind == WALLET_KIND)
                & (CustomerWalletTransaction.metadata_json["booking_id"].as_string() == str(booking.id))
            )
        )
    )
    if already:
        booking.payment_status = "refunded"
        return 0.0
    wallet.available_balance = _round(wallet.available_balance + amount)
    wallet.lifetime_refunds = _round(wallet.lifetime_refunds + amount)
    db.add(
        CustomerWalletTransaction(
            wallet_id=wallet.id,
            user_id=customer.id,
            kind=WALLET_KIND,
            idempotency_key=key,
            title=f"Refund for booking {booking.booking_number}",
            amount=amount,
            balance_after=wallet.available_balance,
            metadata_json={"booking_id": str(booking.id), "booking_number": booking.booking_number,
                           "reason": reason[:200]},
        )
    )

    paid_transactions = db.scalars(
        select(PaymentTransaction).where(
            PaymentTransaction.booking_id == booking.id,
            PaymentTransaction.status == "paid",
        )
    ).all()
    for transaction in paid_transactions:
        _reverse_booking_collection(db, booking, transaction, share=share)

    booking.payment_status = "refunded" if kept <= 0 else "partially_refunded"
    if kept > 0:
        _pay_cancellation_fee(db, booking, kept=kept, paid=paid)
    db.flush()

    try:
        from app.controllers.notification_controller import create_notification_event

        create_notification_event(
            db,
            customer,
            kind="wallet_refund",
            title="Refund added to your wallet",
            body=(
                f"{cedis(amount)} for booking {booking.booking_number} is in your ODOS wallet. "
                f"{reason}"
            ).strip(),
            icon="wallet",
            accent="success",
            action_label="View booking",
            route_type="booking",
            route_target_id=str(booking.id),
        )
    except Exception:  # a notice must never undo a refund
        logger.exception("Could not record the refund notice for booking %s", booking.booking_number)
    return amount


def _pay_cancellation_fee(db: Session, booking: Booking, *, kept: float, paid: float) -> float:
    """Credit the provider the part of a cancelled booking's payment the terms keep (D23).

    Net of commission in the same proportion as a normal release. Uses the
    booking's earning key, so it can never be paid alongside a release.
    """
    from datetime import UTC, datetime

    from sqlalchemy import update

    from app.controllers.wallet_controller import _lock_vendor_wallet
    from app.models.wallet import VendorWalletTransaction

    if kept <= 0 or booking.provider_user_id is None:
        return 0.0
    claimed = db.execute(
        update(Booking)
        .where(Booking.id == booking.id, Booking.earnings_released_at.is_(None))
        .values(earnings_released_at=datetime.now(UTC), earnings_release_reason="cancellation_fee")
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        return 0.0
    commission = _round(float(booking.commission_amount or 0) * (kept / paid)) if paid > 0 else 0.0
    net = _round(kept - commission)
    wallet = _lock_vendor_wallet(db, booking.provider_user_id)
    key = wallet_idempotency.booking_earning(booking.id)
    if db.scalar(select(VendorWalletTransaction.id).where(VendorWalletTransaction.idempotency_key == key)):
        return 0.0
    wallet.available_balance = _round(wallet.available_balance + net)
    wallet.lifetime_earnings = _round(wallet.lifetime_earnings + net)
    wallet.total_commission = _round(wallet.total_commission + commission)
    db.add(VendorWalletTransaction(
        wallet_id=wallet.id, vendor_user_id=booking.provider_user_id, booking_id=booking.id,
        kind="booking_cancellation_fee", idempotency_key=key,
        title=f"Late cancellation fee, booking #{booking.booking_number}",
        amount=net, gross_amount=kept, commission_amount=commission,
        balance_after=wallet.available_balance,
    ))
    booking.earnings_released_at = datetime.now(UTC)
    booking.earnings_release_reason = "cancellation_fee"
    return net


def _reverse_booking_collection(db: Session, booking: Booking, transaction, *, share: float = 1.0) -> None:
    """Undo what record_booking_payment_collection booked for this payment.

    Keyed on the payment transaction: ledger entries are unique per
    (payment_transaction_id, kind), so a replay cannot reverse twice.
    """
    from app.controllers.finance_controller import _create_ledger_entry, get_or_create_platform_treasury_account
    from app.models.payment import PlatformLedgerEntry

    entries = {
        entry.kind: entry
        for entry in db.scalars(
            select(PlatformLedgerEntry).where(PlatformLedgerEntry.payment_transaction_id == transaction.id)
        ).all()
    }
    if "refund_cash_out" in entries:
        return
    received = entries.get("customer_payment_received")
    if received is None:
        return
    account = get_or_create_platform_treasury_account(db, currency=transaction.currency)
    label = f"booking #{booking.booking_number}"
    metadata = {"booking_id": str(booking.id), "booking_number": booking.booking_number,
                "payment_reference": transaction.reference, "refunded_to": "customer_wallet"}

    refund_amount = _round(received.amount * share)
    account.current_balance = _round(account.current_balance - refund_amount)
    account.refunded_total = _round(account.refunded_total + refund_amount)
    _create_ledger_entry(
        db, account, kind="refund_cash_out", direction="debit",
        title=f"Refund to the customer's wallet for {label}",
        description="Booking did not go ahead; the payment was returned.",
        amount=refund_amount, payment_transaction_id=transaction.id, metadata=metadata,
    )
    reserved = entries.get("vendor_liability_reserved")
    if reserved is not None and reserved.amount > 0:
        account.vendor_liability_balance = _round(account.vendor_liability_balance - reserved.amount * share)
        _create_ledger_entry(
            db, account, kind="vendor_liability_reversed", direction="debit",
            title=f"Provider settlement released for {label}",
            description="The held provider funds were returned to the customer.",
            amount=_round(reserved.amount * share), payment_transaction_id=transaction.id, metadata=metadata,
        )
    commission = entries.get("platform_commission_earned")
    if commission is not None and commission.amount > 0:
        account.commission_balance = _round(account.commission_balance - commission.amount * share)
        _create_ledger_entry(
            db, account, kind="platform_commission_reversed", direction="debit",
            title=f"Commission reversed for {label}",
            description="No commission on a booking that did not go ahead.",
            amount=_round(commission.amount * share), payment_transaction_id=transaction.id, metadata=metadata,
        )
