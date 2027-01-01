"""A refund is taken from reserved-but-unsent withdrawals before `available`.

Refunds used to come out of `available_balance` alone. If the vendor had already
requested a withdrawal, the money was sitting in `pending_withdrawal_balance`, so
`available` went negative while the payout stayed reserved at its original size --
and the vendor could be paid more than they earned. See
[test_payout_cannot_exceed_earnings] for the reproduction.

`payout_shortfall` closed the hole by refusing the payout, but refusing it only
converted a silent overpayment into a stuck request: the admin got a refusal with
nothing on screen explaining it, and the vendor's withdrawal sat un-payable.

Reserved-but-unsent money is the right place to claw back from. It has not left
ODOS and it is the money the refund is owed from.

Two things the implementation must not get wrong, both tested here:

  * `processing` is untouchable. The Paystack transfer has been initiated and the
    money may be in flight; reducing it would describe a transfer that has gone.
    `payout_shortfall` remains the backstop for that case.
  * the ledger must still reconcile. `check_vendor_wallet_balances` holds
    `available_balance` to the sum of the wallet's transactions, and the caller
    still writes the full refund as a debit, so releasing part of a reservation
    has to write a matching credit.
"""

from __future__ import annotations

import uuid

import pytest

from app.controllers.wallet_controller import (
    RECLAIMABLE_WITHDRAWAL_STATUSES,
    _reclaim_from_pending_withdrawals,
    payout_shortfall,
)
from app.models.wallet import VendorWalletTransaction, VendorWithdrawalRequest


def _request(db, wallet, amount: float, status: str = "pending", *, age: int = 0):
    """A withdrawal request against `wallet`. `age` orders them, oldest highest."""
    from datetime import UTC, datetime, timedelta

    row = VendorWithdrawalRequest(
        id=uuid.uuid4(),
        wallet_id=wallet.id,
        vendor_user_id=wallet.vendor_user_id,
        status=status,
        amount=amount,
        payout_method_type="mobile_money",
        payout_account_name="Test Vendor",
        payout_account_number="0244000000",
        created_at=datetime.now(UTC) - timedelta(days=age),
        updated_at=datetime.now(UTC),
    )
    db.add(row)
    db.flush()
    return row


def _reserve(wallet, amount: float) -> None:
    """Mirror what requesting a withdrawal does to the wallet."""
    wallet.available_balance = round(wallet.available_balance - amount, 2)
    wallet.pending_withdrawal_balance = round(
        wallet.pending_withdrawal_balance + amount, 2
    )


def test_processing_withdrawals_are_never_reduced(db, make_vendor_wallet):
    """The transfer is already away. This is the one case the guard must not touch."""
    wallet = make_vendor_wallet(balance=500.0)
    wallet.lifetime_earnings = 500.0
    _reserve(wallet, 500.0)
    request = _request(db, wallet, 500.0, status="processing")

    recovered = _reclaim_from_pending_withdrawals(db, wallet, 250.0)

    assert recovered == 0.0
    assert request.amount == 500.0
    assert wallet.pending_withdrawal_balance == 500.0


def test_processing_is_absent_from_the_reclaimable_statuses():
    """Stated directly, because adding it would be an easy and very expensive edit."""
    assert "processing" not in RECLAIMABLE_WITHDRAWAL_STATUSES
    assert "paid" not in RECLAIMABLE_WITHDRAWAL_STATUSES
    assert set(RECLAIMABLE_WITHDRAWAL_STATUSES) == {"pending", "approved"}


@pytest.mark.parametrize("status", ["pending", "approved"])
def test_a_reserved_withdrawal_absorbs_the_refund(db, make_vendor_wallet, status):
    wallet = make_vendor_wallet(balance=500.0)
    wallet.lifetime_earnings = 500.0
    _reserve(wallet, 500.0)
    request = _request(db, wallet, 500.0, status=status)

    recovered = _reclaim_from_pending_withdrawals(db, wallet, 246.51)

    assert recovered == 246.51
    assert request.amount == 253.49
    assert request.status == status, "a part-reduced request stays payable"
    assert wallet.pending_withdrawal_balance == 253.49
    assert wallet.available_balance == 246.51


def test_the_payout_is_payable_again_afterwards(db, make_vendor_wallet):
    """The point of the whole change: (a) refused this payout, (c) makes it correct.

    Reproduces the original numbers -- 500 earned, 500 reserved, 246.51 refunded.
    """
    wallet = make_vendor_wallet(balance=500.0)
    wallet.lifetime_earnings = 500.0
    _reserve(wallet, 500.0)
    request = _request(db, wallet, 500.0)

    # What the refund does: full debit from available, then reclaim the overdraft.
    wallet.available_balance = round(wallet.available_balance - 246.51, 2)
    wallet.lifetime_earnings = round(wallet.lifetime_earnings - 246.51, 2)
    assert wallet.available_balance < 0, "precondition: the refund overdraws"
    _reclaim_from_pending_withdrawals(db, wallet, -wallet.available_balance)

    assert wallet.available_balance == 0.0
    assert payout_shortfall(wallet, request.amount) == 0.0


def test_a_request_reduced_to_nothing_is_rejected(db, make_vendor_wallet):
    """A zero-amount payout is not something to send."""
    wallet = make_vendor_wallet(balance=100.0)
    wallet.lifetime_earnings = 100.0
    _reserve(wallet, 100.0)
    request = _request(db, wallet, 100.0)

    recovered = _reclaim_from_pending_withdrawals(db, wallet, 100.0)

    assert recovered == 100.0
    assert request.amount == 0.0
    assert request.status == "rejected"
    assert request.reviewed_at is not None


def test_only_the_overdrawn_part_is_taken(db, make_vendor_wallet):
    """A vendor with the earnings to cover a refund keeps their withdrawal intact.

    The caller reclaims `-available` after the debit, not the whole refund, so a
    vendor who is still in credit is not disturbed at all.
    """
    wallet = make_vendor_wallet(balance=400.0)
    wallet.lifetime_earnings = 400.0
    _reserve(wallet, 100.0)  # available 300, pending 100
    request = _request(db, wallet, 100.0)

    wallet.available_balance = round(wallet.available_balance - 50.0, 2)
    assert wallet.available_balance == 250.0
    if wallet.available_balance < 0:  # it is not
        _reclaim_from_pending_withdrawals(db, wallet, -wallet.available_balance)

    assert request.amount == 100.0, "nothing should have been reclaimed"
    assert wallet.pending_withdrawal_balance == 100.0


def test_several_requests_are_reduced_newest_first(db, make_vendor_wallet):
    """The request that has waited longest keeps its place in the queue."""
    wallet = make_vendor_wallet(balance=600.0)
    wallet.lifetime_earnings = 600.0
    _reserve(wallet, 600.0)
    oldest = _request(db, wallet, 300.0, age=10)
    newest = _request(db, wallet, 300.0, age=1)

    recovered = _reclaim_from_pending_withdrawals(db, wallet, 400.0)

    assert recovered == 400.0
    assert newest.amount == 0.0 and newest.status == "rejected"
    assert oldest.amount == 200.0, "the older request is only touched for the remainder"


def test_reclaiming_more_than_is_reserved_stops_at_what_exists(db, make_vendor_wallet):
    """The debt beyond what is reserved stays on the wallet for `payout_shortfall`."""
    wallet = make_vendor_wallet(balance=100.0)
    wallet.lifetime_earnings = 100.0
    _reserve(wallet, 100.0)
    _request(db, wallet, 100.0)

    recovered = _reclaim_from_pending_withdrawals(db, wallet, 500.0)

    assert recovered == 100.0
    assert wallet.pending_withdrawal_balance == 0.0


def test_the_ledger_still_reconciles(db, make_vendor_wallet):
    """`available_balance` must equal the sum of the wallet's transactions.

    The caller writes the full refund as a debit, so the released reservation has to
    appear as a credit or the wallet stops being explainable from its own history --
    which `check_vendor_wallet_balances` would then report as a discrepancy.
    """
    from sqlalchemy import select

    wallet = make_vendor_wallet(balance=0.0)
    wallet.lifetime_earnings = 500.0
    wallet.available_balance = 0.0
    wallet.pending_withdrawal_balance = 500.0
    request = _request(db, wallet, 500.0)

    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=wallet.vendor_user_id,
            kind="sale_settlement",
            title="Seed",
            amount=500.0,
            balance_after=500.0,
        )
    )
    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=wallet.vendor_user_id,
            withdrawal_request_id=request.id,
            kind="withdrawal_requested",
            title="Withdrawal requested",
            amount=-500.0,
            balance_after=0.0,
        )
    )
    # The refund debit the caller writes.
    wallet.available_balance = round(wallet.available_balance - 246.51, 2)
    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=wallet.vendor_user_id,
            kind="refund_reversal",
            title="Refund reversal",
            amount=-246.51,
            balance_after=wallet.available_balance,
        )
    )
    _reclaim_from_pending_withdrawals(db, wallet, -wallet.available_balance)
    db.flush()

    rows = db.scalars(
        select(VendorWalletTransaction).where(
            VendorWalletTransaction.vendor_user_id == wallet.vendor_user_id
        )
    ).all()
    assert round(sum(row.amount for row in rows), 2) == round(wallet.available_balance, 2)


def test_a_second_refund_against_one_withdrawal_does_not_break_the_unique_row(
    db, make_vendor_wallet
):
    """`uq_vendor_wallet_tx_vendor_withdrawal_kind` is UNIQUE on
    (vendor_user_id, withdrawal_request_id, kind).

    A second refund against the same withdrawal would otherwise insert a second
    `withdrawal_reduced` row and raise IntegrityError -- surfacing as a 500 on a
    refund that had otherwise worked. Two returns against one large pending
    withdrawal is ordinary. The row accumulates instead.
    """
    from sqlalchemy import select

    wallet = make_vendor_wallet(balance=1000.0)
    wallet.lifetime_earnings = 1000.0
    _reserve(wallet, 1000.0)
    request = _request(db, wallet, 1000.0)

    _reclaim_from_pending_withdrawals(db, wallet, 100.0)
    _reclaim_from_pending_withdrawals(db, wallet, 150.0)
    db.flush()

    rows = db.scalars(
        select(VendorWalletTransaction).where(
            VendorWalletTransaction.withdrawal_request_id == request.id,
            VendorWalletTransaction.kind == "withdrawal_reduced",
        )
    ).all()
    assert len(rows) == 1, "the constraint allows exactly one row per withdrawal"
    assert rows[0].amount == 250.0, "both reductions are represented"
    assert request.amount == 750.0


def test_nothing_happens_when_there_is_nothing_to_reclaim(db, make_vendor_wallet):
    wallet = make_vendor_wallet(balance=100.0)
    wallet.lifetime_earnings = 100.0
    assert _reclaim_from_pending_withdrawals(db, wallet, 50.0) == 0.0
    assert _reclaim_from_pending_withdrawals(db, wallet, 0.0) == 0.0
    assert _reclaim_from_pending_withdrawals(db, wallet, -5.0) == 0.0


# --- what the approving admin is shown ------------------------------------
#
# `payout_shortfall` refusing a payout is only half an answer: the admin pressing
# "Send via Paystack" could see neither the negative balance nor any reason for the
# refusal. The amount now travels to the dashboard, computed by the same function
# that enforces it so the screen and the guard cannot disagree.


@pytest.mark.parametrize(
    "status,expect_reported",
    [
        ("pending", True),
        ("approved", True),
        ("paid", False),
        ("rejected", False),
        ("failed", False),
        ("processing", False),
    ],
)
def test_the_shortfall_is_reported_only_while_the_payout_can_be_made(
    db, make_user, make_vendor_wallet, status, expect_reported
):
    """Once `paid`, the amount is already inside `total_withdrawn`, so asking
    "would paying this overshoot" counts it twice.

    The already-overpaid request in the QA data reported a 739.53 shortfall on a
    493.02 payout that way -- a number with no meaning, on a row nobody can act on.
    """
    from app.controllers.wallet_controller import (
        _serialize_admin_vendor_withdrawal_request,
    )

    wallet = make_vendor_wallet(balance=0.0)
    wallet.lifetime_earnings = 246.51
    wallet.total_withdrawn = 0.0
    request = _request(db, wallet, 493.02, status=status)
    db.flush()

    read = _serialize_admin_vendor_withdrawal_request(
        db, request, store_name_map={}, admin=make_user(role="admin")
    )

    assert (read.payout_shortfall > 0) is expect_reported
    if expect_reported:
        assert read.payout_shortfall == 246.51


def test_the_admin_is_sent_what_it_takes_to_explain_the_refusal(db, make_user, make_vendor_wallet):
    """Earned, already paid and the shortfall -- the three numbers the warning needs."""
    from app.controllers.wallet_controller import (
        _serialize_admin_vendor_withdrawal_request,
    )

    wallet = make_vendor_wallet(balance=-246.51)
    wallet.lifetime_earnings = 246.51
    wallet.total_withdrawn = 100.0
    request = _request(db, wallet, 493.02)
    db.flush()

    read = _serialize_admin_vendor_withdrawal_request(
        db, request, store_name_map={}, admin=make_user(role="admin")
    )

    assert read.wallet_lifetime_earnings == 246.51
    assert read.wallet_total_withdrawn == 100.0
    assert read.wallet_available_balance == -246.51
    assert read.payout_shortfall == 346.51
