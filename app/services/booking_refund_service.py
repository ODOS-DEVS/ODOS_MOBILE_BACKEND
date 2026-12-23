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


def refund_booking_to_wallet(db: Session, booking: Booking, *, reason: str) -> float:
    """Return what was paid for `booking` to the customer's wallet. Returns the amount."""
    from app.controllers.customer_wallet_controller import get_or_create_customer_wallet_for_update
    from app.models import CustomerWalletTransaction, PaymentTransaction, User

    amount = _round(booking.amount_paid)
    if amount <= 0 or booking.payment_status == "refunded":
        return 0.0

    # Exactly once (D22, BIZ-040). Five parallel cancels each saw an unrefunded
    # booking and each credited the wallet. Take the booking row lock (a no-op
    # when the caller already holds it) and re-read the refund state the
    # database has, not this session's copy.
    current = db.execute(
        select(Booking.payment_status).where(Booking.id == booking.id).with_for_update()
    ).scalar_one_or_none()
    if current == "refunded":
        booking.payment_status = "refunded"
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

    # Checked after the wallet lock, so a credit committed by a request we
    # waited on is visible; the unique key is the floor under both locks.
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
        _reverse_booking_collection(db, booking, transaction)

    booking.payment_status = "refunded"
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


def _reverse_booking_collection(db: Session, booking: Booking, transaction) -> None:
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

    refund_amount = _round(received.amount)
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
        account.vendor_liability_balance = _round(account.vendor_liability_balance - reserved.amount)
        _create_ledger_entry(
            db, account, kind="vendor_liability_reversed", direction="debit",
            title=f"Provider settlement released for {label}",
            description="The held provider funds were returned to the customer.",
            amount=_round(reserved.amount), payment_transaction_id=transaction.id, metadata=metadata,
        )
    commission = entries.get("platform_commission_earned")
    if commission is not None and commission.amount > 0:
        account.commission_balance = _round(account.commission_balance - commission.amount)
        _create_ledger_entry(
            db, account, kind="platform_commission_reversed", direction="debit",
            title=f"Commission reversed for {label}",
            description="No commission on a booking that did not go ahead.",
            amount=_round(commission.amount), payment_transaction_id=transaction.id, metadata=metadata,
        )
