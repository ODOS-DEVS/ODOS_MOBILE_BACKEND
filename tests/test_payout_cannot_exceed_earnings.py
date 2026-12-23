"""A vendor must never be paid more than they have earned, net of refunds.

Found by reproducing it end to end on a running stack:

    vendor withdraws their whole balance   available 493.02 -> 0, pending 493.02
    a refund is settled                    -246.51 from available (already 0)
                                           available -246.51, lifetime 246.51
    admin marks the withdrawal paid        total_withdrawn 493.02

    earned 246.51, paid 493.02, OVERPAID BY 246.51

Two things made it hard to see. The wallet's own invariant never broke --
`available + pending == lifetime - withdrawn` held at every step, because the negative
available balance IS the record of the debt. And the platform treasury check passed, because
the treasury held cash belonging to OTHER vendors' sales.

So the two existing guards answer "do we hold the money?" but nothing answered "has this
vendor earned it?". `payout_shortfall` is that second question.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.controllers.wallet_controller import payout_shortfall


@dataclass
class _Wallet:
    lifetime_earnings: float
    total_withdrawn: float


def test_the_reproduced_overpayment_is_detected():
    """The exact numbers from the run that lost money."""
    assert payout_shortfall(_Wallet(246.51, 0.0), 493.02) == 246.51


def test_a_payout_of_exactly_what_was_earned_is_allowed():
    """The boundary matters: equal is fine, and float noise must not make it look otherwise."""
    assert payout_shortfall(_Wallet(262.35, 0.0), 262.35) == 0.0


def test_a_second_withdrawal_counts_what_was_already_paid():
    """Earned 1000, already took 500, asking for 500 -- allowed, and 500.01 is not."""
    assert payout_shortfall(_Wallet(1000.0, 500.0), 500.0) == 0.0
    assert payout_shortfall(_Wallet(1000.0, 500.0), 500.01) == 0.01


def test_one_pesewa_over_is_caught():
    assert payout_shortfall(_Wallet(100.0, 0.0), 100.01) == 0.01


def test_a_wallet_that_has_earned_nothing_can_be_paid_nothing():
    assert payout_shortfall(_Wallet(0.0, 0.0), 50.0) == 50.0


def test_none_values_are_treated_as_zero_rather_than_crashing():
    """A freshly created wallet row may carry NULLs; the guard must still answer."""
    assert payout_shortfall(_Wallet(None, None), 10.0) == 10.0


def test_accumulated_float_noise_does_not_block_a_legitimate_payout():
    """The failure direction that matters for a vendor waiting to be paid.

    Sums of money in this schema are `double precision`, so a lifetime built from many
    settlements will not be exactly representable. The guard must not refuse a payout over a
    fraction of a pesewa it invented itself.
    """
    lifetime = sum([19.99 * 0.99] * 100)          # not exactly 1979.01
    assert payout_shortfall(_Wallet(lifetime, 0.0), round(lifetime, 2)) == 0.0
