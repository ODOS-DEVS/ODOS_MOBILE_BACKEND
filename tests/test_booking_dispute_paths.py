"""Raising and withdrawing a booking dispute must not 500.

Both paths were broken, and both failed the same way a user would meet them: HTTP 500,
"Something went wrong on our end." A dispute is the customer's only protection once a provider
has marked work complete — while it was broken, the escrow grace window simply expired and paid
the provider out. Reproduced on a running stack before the fix.

    POST /api/bookings/{id}/dispute
        TypeError: record_status_change() got an unexpected keyword argument 'metadata_json'
        The COLUMN is `metadata_json`; the function's parameter is `metadata`.

    POST /api/bookings/{id}/dispute/withdraw
        BookingTransitionError: "The booking is already in that state."
        It called record_status_change(to_status=booking.status) — asking the state machine to
        move a booking to the state it is already in — and, unlike the raise path, caught
        nothing.

Neither had a test. These are those tests, written against the signatures and the state
machine rather than the HTTP layer, so they fail for the right reason.
"""

from __future__ import annotations

import inspect

import pytest

from app.services.service_booking_service import record_status_change
from app.services.service_booking_state import BookingTransitionError, can_transition


def test_record_status_change_takes_metadata_not_metadata_json():
    """The exact keyword that raised TypeError and 500'd every dispute."""
    parameters = inspect.signature(record_status_change).parameters
    assert "metadata" in parameters
    assert "metadata_json" not in parameters


def test_no_caller_passes_the_column_name_as_the_keyword():
    """Guards the mistake itself, not just the two places it had been made."""
    import pathlib
    import re

    root = pathlib.Path(__file__).resolve().parent.parent / "app"
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        source = path.read_text()
        for match in re.finditer(r"record_status_change\((?:[^()]|\([^()]*\))*\)", source):
            if "metadata_json=" in match.group(0):
                line = source[: match.start()].count("\n") + 1
                offenders.append(f"{path.relative_to(root)}:{line}")
    assert not offenders, (
        "record_status_change takes `metadata=`; passing the column name raises TypeError "
        "at runtime: " + ", ".join(offenders)
    )


def test_a_booking_cannot_transition_to_its_own_status():
    """Why withdrawing had to stop pretending to be a transition."""
    verdict = can_transition("disputed", "disputed", actor_role="customer")
    assert not verdict.allowed
    assert "already in that state" in (verdict.reason or "")


@pytest.mark.parametrize("target", ["completed", "cancelled"])
def test_leaving_a_dispute_is_reserved_for_an_administrator(target):
    """A customer dropping a complaint does not get to decide where the money goes.

    This is what makes "log it, do not transition" the correct behaviour on withdraw: there
    is no move the withdrawing party is entitled to make.
    """
    for role in ("customer", "provider"):
        verdict = can_transition("disputed", target, actor_role=role)
        assert not verdict.allowed, f"{role} should not move a disputed booking to {target}"
    assert can_transition("disputed", target, actor_role="admin").allowed


def test_a_customer_may_still_raise_a_dispute_after_completion():
    """The window the broken code took away: completed -> disputed, by the customer."""
    assert can_transition("completed", "disputed", actor_role="customer").allowed


def test_a_provider_cannot_dispute_their_own_completed_booking():
    assert not can_transition("completed", "disputed", actor_role="provider").allowed


def test_the_transition_error_is_the_catchable_type():
    """The raise path catches BookingTransitionError; it must stay that type."""
    assert issubclass(BookingTransitionError, ValueError)


class TestWithdrawingReturnsTheBookingWhereItWas:
    """Withdrawing a complaint must undo it, not strand the booking.

    Fixing the 500 by logging without transitioning left a worse flow than the crash in one
    respect: a customer who raised a complaint and thought better of it sat in `disputed`
    waiting for an administrator to settle a dispute nobody was making — and the booking had
    already left the admin dispute queue, which lists OPEN disputes.

    Withdrawing is an undo, not a ruling, so the booking returns to the status the dispute was
    raised from. That status is read off the timeline because a dispute can start from
    `confirmed`, `in_progress` or `completed`, and assuming `completed` would mark work done
    that never happened.
    """

    @staticmethod
    @pytest.mark.parametrize("origin", ["confirmed", "in_progress", "completed"])
    def test_every_status_a_dispute_can_start_from_can_be_returned_to(origin):
        assert can_transition(origin, "disputed", actor_role="customer").allowed
        assert can_transition("disputed", origin, actor_role="system").allowed

    @staticmethod
    @pytest.mark.parametrize("origin", ["confirmed", "in_progress", "completed"])
    def test_neither_party_may_make_that_move_themselves(origin):
        """`system` is the withdrawal path. A customer cannot ask for it directly."""
        for role in ("customer", "provider"):
            assert not can_transition("disputed", origin, actor_role=role).allowed

    @staticmethod
    def test_settling_a_dispute_as_cancelled_is_still_administrators_only():
        """The undo must not have widened who can decide where the money goes."""
        for role in ("customer", "provider", "system"):
            assert not can_transition("disputed", "cancelled", actor_role=role).allowed
        assert can_transition("disputed", "cancelled", actor_role="admin").allowed
