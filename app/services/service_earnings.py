"""Paying a provider for completed work.

Mirrors how order settlement credits a vendor wallet, with one difference
that matters: a booking's commission split was frozen onto the row when the
booking was agreed, so this pays what the provider was promised rather than
recomputing against whatever the platform rate happens to be today.

Only money actually collected is released. A free consultation credits
nothing, and the proportional split is kept rather than assuming the full
amount: it costs nothing when a booking is paid in full, which is now every
paid booking, and it keeps the arithmetic correct for bookings taken under
the earlier deposit rules and for any future partial refund.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.controllers.wallet_controller import _lock_vendor_wallet, _round_money
from app.models.service import Booking
from app.models.wallet import VendorWalletTransaction
from app.services import wallet_idempotency


class EarningsError(RuntimeError):
    """Earnings could not be released."""


def release_booking_earnings(db: Session, booking: Booking) -> float:
    """Credit the provider for a completed booking. Returns the amount.

    Idempotent via `earnings_released_at`: a retried completion, a webhook
    replay or an admin re-running the step cannot pay twice.
    """

    if booking.status != "completed":
        raise EarningsError("Earnings are released when a booking completes.")
    if booking.earnings_released_at is not None:
        return 0.0
    if booking.provider_user_id is None:
        # The provider account was removed. The liability stays in treasury
        # rather than being silently written off; finance resolves it.
        return 0.0

    collected = _round_money(booking.amount_paid)
    if collected <= 0:
        # Nothing was taken through the platform -- a pay-in-person booking.
        # Mark it settled so the sweeper stops reconsidering it.
        booking.earnings_released_at = datetime.now(UTC)
        return 0.0

    # Exactly once (D22, BIZ-041). Four parallel confirmations each read
    # earnings_released_at as empty on their own copy of the row and each
    # credited the provider. Claim the release with a compare-and-set: only
    # the request whose UPDATE matches a still-unreleased row goes on to pay.
    released_at = datetime.now(UTC)
    claimed = db.execute(
        update(Booking)
        .where(Booking.id == booking.id, Booking.earnings_released_at.is_(None))
        .values(earnings_released_at=released_at)
        .execution_options(synchronize_session=False)
    ).rowcount
    if not claimed:
        db.refresh(booking, attribute_names=["earnings_released_at"])
        return 0.0

    # Release in proportion to what was actually collected, using the rate
    # agreed at booking time.
    total = _round_money(booking.total_amount)
    share = (collected / total) if total > 0 else 1.0
    commission_amount = _round_money(booking.commission_amount * share)
    net_amount = _round_money(collected - commission_amount)

    wallet = _lock_vendor_wallet(db, booking.provider_user_id)
    key = wallet_idempotency.booking_earning(booking.id)
    if db.scalar(select(VendorWalletTransaction.id).where(VendorWalletTransaction.idempotency_key == key)):
        booking.earnings_released_at = released_at
        return 0.0
    wallet.available_balance = _round_money(wallet.available_balance + net_amount)
    wallet.lifetime_earnings = _round_money(wallet.lifetime_earnings + net_amount)
    wallet.total_commission = _round_money(wallet.total_commission + commission_amount)

    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=booking.provider_user_id,
            booking_id=booking.id,
            kind="booking_earning",
            idempotency_key=key,
            title=f"Service booking #{booking.booking_number}",
            amount=net_amount,
            gross_amount=collected,
            commission_amount=commission_amount,
            balance_after=wallet.available_balance,
        )
    )

    booking.earnings_released_at = released_at
    return net_amount
