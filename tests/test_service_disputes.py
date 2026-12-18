"""The case around a disputed booking.

A booking could already be `disputed` and an admin could already settle it.
What was missing was the argument: what the customer says went wrong, what the
provider says back, and what either can show. Somebody was being asked to
decide where real money goes from a status and one line of free text.

Properties under test:

  * A dispute never moves money, and never moves the booking by itself. The
    escrow and the state machine each keep exactly one path.
  * One live dispute per booking.
  * Each side owns its own words: the claimant cannot also answer, and the
    respondent cannot withdraw.
  * A settled case is immutable. Evidence filed after a resolution would
    change the apparent basis of a decision already made.
"""

from __future__ import annotations

import uuid

import pytest

from app.models.service import Booking, BookingDispute
from app.services.service_disputes import (
    DISPUTE_OUTCOMES_SOUGHT,
    DISPUTE_REASONS,
    MAX_EVIDENCE_PER_DISPUTE,
    DisputeError,
    attach_evidence,
    raise_dispute,
    respond,
    settle,
    withdraw,
)


class FakeDb:
    """Enough session for the lookups these functions make.

    `existing` is the open dispute a booking already has, if any; `counts` is
    what the evidence tally returns.
    """

    def __init__(self, existing: BookingDispute | None = None, counts: int = 0):
        self.existing = existing
        self.counts = counts
        self.added: list = []
        self.flushes = 0

    def scalar(self, stmt):
        # Two shapes reach here: the open-dispute lookup and the evidence
        # count. The count is an integer; everything else wants the row.
        text = str(stmt).lower()
        if "count" in text:
            return self.counts
        if "service_quotations" in text:
            return None
        return self.existing

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        self.flushes += 1

    def get(self, _model, _pk):
        return None


def make_booking(**overrides) -> Booking:
    booking = Booking(
        id=overrides.pop("id", uuid.uuid4()),
        booking_number=overrides.pop("booking_number", "BKG-100001"),
        service_id="svc_1",
        store_id="store_1",
        customer_user_id=uuid.uuid4(),
        provider_user_id=uuid.uuid4(),
        booking_type="request",
        status=overrides.pop("status", "completed"),
    )
    booking.total_amount = overrides.pop("total_amount", 400.0)
    booking.amount_paid = overrides.pop("amount_paid", 400.0)
    booking.earnings_released_at = overrides.pop("earnings_released_at", None)
    for key, value in overrides.items():
        setattr(booking, key, value)
    return booking


def make_dispute(**overrides) -> BookingDispute:
    dispute = BookingDispute(
        id=overrides.pop("id", uuid.uuid4()),
        reference=overrides.pop("reference", "DSP-100001"),
        booking_id=overrides.pop("booking_id", uuid.uuid4()),
        raised_by_user_id=overrides.pop("raised_by_user_id", uuid.uuid4()),
        raised_by_role=overrides.pop("raised_by_role", "customer"),
        reason_code=overrides.pop("reason_code", "work_incomplete"),
        description=overrides.pop(
            "description", "Only two of the four sockets were actually fitted."
        ),
    )
    dispute.status = overrides.pop("status", "open")
    dispute.respondent_statement = overrides.pop("respondent_statement", None)
    dispute.resolution = overrides.pop("resolution", None)
    dispute.resolution_note = overrides.pop("resolution_note", None)
    dispute.resolved_at = overrides.pop("resolved_at", None)
    for key, value in overrides.items():
        setattr(dispute, key, value)
    return dispute


COMPLAINT = "Only two of the four sockets were actually fitted and one sparks."


# --- raising ---------------------------------------------------------------


class TestRaisingADispute:
    def test_records_the_complaint(self):
        booking = make_booking()
        dispute = raise_dispute(
            FakeDb(),
            booking,
            raised_by_user_id=booking.customer_user_id,
            raised_by_role="customer",
            reason_code="work_incomplete",
            description=COMPLAINT,
            desired_outcome="partial_refund",
        )

        assert dispute.reason_code == "work_incomplete"
        assert dispute.description == COMPLAINT
        assert dispute.desired_outcome == "partial_refund"
        assert dispute.status == "open"

    def test_does_not_move_the_booking(self):
        """The state machine owns the lifecycle. If this moved the booking
        too, there would be two places deciding what a booking may do."""
        booking = make_booking(status="completed")
        raise_dispute(
            FakeDb(),
            booking,
            raised_by_user_id=booking.customer_user_id,
            raised_by_role="customer",
            reason_code="work_incomplete",
            description=COMPLAINT,
        )
        assert booking.status == "completed"

    def test_does_not_touch_the_money(self):
        booking = make_booking(amount_paid=400.0)
        raise_dispute(
            FakeDb(),
            booking,
            raised_by_user_id=booking.customer_user_id,
            raised_by_role="customer",
            reason_code="work_incomplete",
            description=COMPLAINT,
        )
        assert booking.amount_paid == 400.0
        assert booking.earnings_released_at is None

    def test_gets_a_reference_support_can_quote(self):
        booking = make_booking()
        dispute = raise_dispute(
            FakeDb(),
            booking,
            raised_by_user_id=booking.customer_user_id,
            raised_by_role="customer",
            reason_code="work_incomplete",
            description=COMPLAINT,
        )
        assert dispute.reference.startswith("DSP-")

    def test_refuses_a_second_open_dispute(self):
        booking = make_booking()
        with pytest.raises(DisputeError, match="already an open dispute"):
            raise_dispute(
                FakeDb(existing=make_dispute()),
                booking,
                raised_by_user_id=booking.customer_user_id,
                raised_by_role="customer",
                reason_code="work_incomplete",
                description=COMPLAINT,
            )

    def test_refuses_a_complaint_too_short_to_investigate(self):
        booking = make_booking()
        with pytest.raises(DisputeError, match="more detail"):
            raise_dispute(
                FakeDb(),
                booking,
                raised_by_user_id=booking.customer_user_id,
                raised_by_role="customer",
                reason_code="work_incomplete",
                description="bad",
            )

    def test_refuses_an_unknown_reason(self):
        booking = make_booking()
        with pytest.raises(DisputeError, match="reason"):
            raise_dispute(
                FakeDb(),
                booking,
                raised_by_user_id=booking.customer_user_id,
                raised_by_role="customer",
                reason_code="vibes",
                description=COMPLAINT,
            )

    def test_refuses_an_unknown_desired_outcome(self):
        booking = make_booking()
        with pytest.raises(DisputeError):
            raise_dispute(
                FakeDb(),
                booking,
                raised_by_user_id=booking.customer_user_id,
                raised_by_role="customer",
                reason_code="work_incomplete",
                description=COMPLAINT,
                desired_outcome="a new kitchen",
            )

    @pytest.mark.parametrize("reason", DISPUTE_REASONS)
    def test_every_published_reason_is_accepted(self, reason):
        booking = make_booking()
        dispute = raise_dispute(
            FakeDb(),
            booking,
            raised_by_user_id=booking.customer_user_id,
            raised_by_role="customer",
            reason_code=reason,
            description=COMPLAINT,
        )
        assert dispute.reason_code == reason

    @pytest.mark.parametrize("outcome", DISPUTE_OUTCOMES_SOUGHT)
    def test_every_published_outcome_is_accepted(self, outcome):
        booking = make_booking()
        dispute = raise_dispute(
            FakeDb(),
            booking,
            raised_by_user_id=booking.customer_user_id,
            raised_by_role="customer",
            reason_code="other",
            description=COMPLAINT,
            desired_outcome=outcome,
        )
        assert dispute.desired_outcome == outcome


# --- the right of reply ----------------------------------------------------


class TestResponding:
    def test_records_the_providers_account(self):
        dispute = make_dispute()
        respond(
            FakeDb(),
            dispute,
            statement="All four were fitted; the fourth is on the other wall.",
        )

        assert dispute.respondent_statement.startswith("All four were fitted")
        assert dispute.respondent_responded_at is not None

    def test_replaces_rather_than_appends(self):
        """An administrator needs one current position per side, not a
        transcript to reconstruct. The conversation is the chat thread."""
        dispute = make_dispute(respondent_statement="An earlier, worse answer.")
        respond(FakeDb(), dispute, statement="All four were fitted, as agreed.")

        assert "earlier" not in dispute.respondent_statement

    def test_refuses_a_response_too_short_to_weigh(self):
        with pytest.raises(DisputeError, match="more detail"):
            respond(FakeDb(), make_dispute(), statement="no")

    def test_cannot_answer_a_settled_case(self):
        dispute = make_dispute(status="resolved")
        with pytest.raises(DisputeError, match="already been settled"):
            respond(FakeDb(), dispute, statement="I would like to add something now.")


# --- evidence --------------------------------------------------------------


class TestEvidence:
    def test_files_a_photograph_against_the_case(self):
        dispute = make_dispute()
        evidence = attach_evidence(
            FakeDb(),
            dispute,
            uploaded_by_user_id=uuid.uuid4(),
            actor_role="customer",
            file_url="https://cdn/odos/evidence-1.jpg",
            file_kind="image",
            caption="The socket that sparks.",
        )

        assert evidence.actor_role == "customer"
        assert evidence.caption == "The socket that sparks."

    def test_attributes_each_file_to_the_side_that_filed_it(self):
        dispute = make_dispute()
        theirs = attach_evidence(
            FakeDb(),
            dispute,
            uploaded_by_user_id=uuid.uuid4(),
            actor_role="provider",
            file_url="https://cdn/odos/evidence-2.jpg",
            file_kind="image",
        )
        assert theirs.actor_role == "provider"

    def test_caps_what_one_side_can_file(self):
        dispute = make_dispute()
        with pytest.raises(DisputeError, match="files on a dispute"):
            attach_evidence(
                FakeDb(counts=MAX_EVIDENCE_PER_DISPUTE),
                dispute,
                uploaded_by_user_id=uuid.uuid4(),
                actor_role="customer",
                file_url="https://cdn/odos/evidence-16.jpg",
                file_kind="image",
            )

    def test_cannot_file_against_a_settled_case(self):
        """Evidence landing after a resolution would change the apparent
        basis of a decision that has already moved money."""
        dispute = make_dispute(status="resolved", resolution="completed")
        with pytest.raises(DisputeError, match="already been settled"):
            attach_evidence(
                FakeDb(),
                dispute,
                uploaded_by_user_id=uuid.uuid4(),
                actor_role="customer",
                file_url="https://cdn/odos/late.jpg",
                file_kind="image",
            )

    def test_blank_captions_are_dropped_rather_than_stored(self):
        dispute = make_dispute()
        evidence = attach_evidence(
            FakeDb(),
            dispute,
            uploaded_by_user_id=uuid.uuid4(),
            actor_role="customer",
            file_url="https://cdn/odos/evidence-3.jpg",
            file_kind="image",
            caption="   ",
        )
        assert evidence.caption is None


# --- settling --------------------------------------------------------------


class TestSettling:
    def test_records_the_outcome_and_its_reasoning(self):
        dispute = make_dispute()
        admin_id = uuid.uuid4()
        settle(
            FakeDb(),
            dispute,
            resolution="cancelled",
            note="Photographs support the customer. Refunding.",
            resolved_by_user_id=admin_id,
        )

        assert dispute.status == "resolved"
        assert dispute.resolution == "cancelled"
        assert dispute.resolution_note == "Photographs support the customer. Refunding."
        assert dispute.resolved_by_user_id == admin_id
        assert dispute.resolved_at is not None

    def test_does_not_move_money_itself(self):
        """One path to the escrow, and it is not this one. The admin
        controller releases, then records the outcome here."""
        booking = make_booking(amount_paid=400.0)
        dispute = make_dispute(booking_id=booking.id)
        settle(
            FakeDb(),
            dispute,
            resolution="completed",
            note="Work stands.",
            resolved_by_user_id=uuid.uuid4(),
        )
        assert booking.earnings_released_at is None

    def test_refuses_an_outcome_the_escrow_cannot_express(self):
        with pytest.raises(DisputeError, match="completed or cancelled"):
            settle(
                FakeDb(),
                make_dispute(),
                resolution="partially",
                note="Split it.",
                resolved_by_user_id=uuid.uuid4(),
            )

    def test_cannot_settle_the_same_case_twice(self):
        dispute = make_dispute(status="resolved", resolution="completed")
        with pytest.raises(DisputeError, match="already been settled"):
            settle(
                FakeDb(),
                dispute,
                resolution="cancelled",
                note="Changed my mind.",
                resolved_by_user_id=uuid.uuid4(),
            )


# --- withdrawing -----------------------------------------------------------


class TestWithdrawing:
    def test_keeps_the_record_rather_than_deleting_it(self):
        """A provider who was accused and cleared has an interest in the
        record saying so."""
        dispute = make_dispute()
        withdraw(FakeDb(), dispute)

        assert dispute.status == "withdrawn"
        assert dispute.resolved_at is not None

    def test_cannot_withdraw_a_settled_case(self):
        dispute = make_dispute(status="resolved")
        with pytest.raises(DisputeError, match="already been settled"):
            withdraw(FakeDb(), dispute)
