"""A customer's complaint about work they paid for, and the case around it.

The booking lifecycle already had a `disputed` status and an admin endpoint
to settle it either way. What it did not have was the argument: what the
customer says went wrong, what the provider says in reply, and what either
of them can show. An administrator was being asked to decide where real money
goes from a status and one line of free text.

This module owns the case record. It does not move money and does not move
the booking: `record_status_change` still owns the lifecycle and
`confirm_and_release` still owns the escrow, so there is exactly one path to
each. Raising a dispute writes a row and asks the state machine to move the
booking; settling one writes the outcome onto the row the admin controller
has already acted on.

Who may raise one is the state machine's answer, not ours -- today that is
the customer alone. A provider does not need this route: their protection
against a customer who stops replying is `auto_release_at`, which pays them
without anyone's agreement. What a provider needs is the right of reply, and
that is `respond`.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.service import Booking, BookingDispute, BookingDisputeEvidence

#: Why a booking is being disputed. Short and countable on purpose: "how
#: often is work left unfinished" is a question operations will ask, and prose
#: cannot answer it. The prose is still kept, in `description`.
DISPUTE_REASONS = (
    "work_not_done",        # nothing was delivered
    "work_incomplete",      # started, not finished
    "work_unsatisfactory",  # done, but badly
    "not_as_described",     # not the service that was sold
    "provider_no_show",     # never turned up
    "scope_disagreement",   # the two sides read the agreement differently
    "overcharged",          # billed beyond what was agreed
    "other",
)

#: What the customer is asking for. Recorded rather than inferred: a complaint
#: about a late job and a demand for a full refund are different asks, and an
#: administrator guessing between them is how a resolution satisfies nobody.
DISPUTE_OUTCOMES_SOUGHT = (
    "full_refund",
    "partial_refund",
    "work_completed",  # finish the job, keep the money where it is
    "redo",
    "other",
)

#: How many files one case may carry, per side.
MAX_EVIDENCE_PER_DISPUTE = 15


class DisputeError(RuntimeError):
    """The dispute cannot be created or changed as asked."""


def _generate_reference(db: Session) -> str:
    """A human reference support can quote back, shaped like the others."""

    for _ in range(10):
        candidate = f"DSP-{secrets.randbelow(900000) + 100000}"
        if not db.scalar(
            select(BookingDispute.id).where(BookingDispute.reference == candidate)
        ):
            return candidate
    raise DisputeError("We couldn't create a dispute reference right now.")


def open_dispute_for(db: Session, booking_id) -> BookingDispute | None:
    """The live dispute on a booking, if there is one."""

    return db.scalar(
        select(BookingDispute).where(
            BookingDispute.booking_id == booking_id,
            BookingDispute.status == "open",
        )
    )


def raise_dispute(
    db: Session,
    booking: Booking,
    *,
    raised_by_user_id,
    raised_by_role: str,
    reason_code: str,
    description: str,
    desired_outcome: str | None = None,
) -> BookingDispute:
    """Open a case against a booking.

    Does not touch the booking's status -- the caller asks the state machine
    for that, so the one place that decides whether a transition is legal
    stays the only place that makes it. If that move is refused, the caller's
    transaction rolls back and this row goes with it.

    The partial unique index is what actually stops a second open dispute; the
    check here is to give a readable error rather than an integrity violation.
    """

    if reason_code not in DISPUTE_REASONS:
        raise DisputeError("Choose a reason for the dispute.")
    if desired_outcome is not None and desired_outcome not in DISPUTE_OUTCOMES_SOUGHT:
        raise DisputeError("Choose what you would like done about it.")

    body = (description or "").strip()
    if len(body) < 20:
        # A one-word complaint cannot be investigated, and asking for the
        # detail now is cheaper than a support thread extracting it later.
        raise DisputeError(
            "Describe what went wrong in a little more detail, so this can be looked into."
        )

    if open_dispute_for(db, booking.id) is not None:
        raise DisputeError("There is already an open dispute on this booking.")

    dispute = BookingDispute(
        reference=_generate_reference(db),
        booking_id=booking.id,
        raised_by_user_id=raised_by_user_id,
        raised_by_role=raised_by_role,
        reason_code=reason_code,
        description=body,
        desired_outcome=desired_outcome,
        # Stated rather than left to the column default, which only applies
        # at INSERT: callers read this row back before the flush, and a
        # status of None would read as "no status" to anything checking it.
        status="open",
    )
    db.add(dispute)
    db.flush()
    return dispute


def respond(
    db: Session, dispute: BookingDispute, *, statement: str
) -> BookingDispute:
    """The provider's account of the work.

    Replaces rather than appends. This is a position, not a conversation --
    the conversation is the chat thread, and an administrator reading a case
    needs one current statement from each side rather than a transcript to
    reconstruct.
    """

    if dispute.status != "open":
        raise DisputeError("This dispute has already been settled.")

    body = (statement or "").strip()
    if len(body) < 20:
        raise DisputeError("Give a little more detail in your response.")

    dispute.respondent_statement = body
    dispute.respondent_responded_at = datetime.now(UTC)
    return dispute


def attach_evidence(
    db: Session,
    dispute: BookingDispute,
    *,
    uploaded_by_user_id,
    actor_role: str,
    file_url: str,
    file_kind: str,
    file_name: str | None = None,
    caption: str | None = None,
) -> BookingDisputeEvidence:
    """File one photograph or document in support of a side's account."""

    if dispute.status != "open":
        raise DisputeError("This dispute has already been settled.")

    filed = db.scalar(
        select(func.count())
        .select_from(BookingDisputeEvidence)
        .where(
            BookingDisputeEvidence.dispute_id == dispute.id,
            BookingDisputeEvidence.actor_role == actor_role,
        )
    )
    if (filed or 0) >= MAX_EVIDENCE_PER_DISPUTE:
        raise DisputeError(
            f"You can file {MAX_EVIDENCE_PER_DISPUTE} files on a dispute."
        )

    evidence = BookingDisputeEvidence(
        dispute_id=dispute.id,
        uploaded_by_user_id=uploaded_by_user_id,
        actor_role=actor_role,
        file_url=file_url,
        file_kind=file_kind,
        file_name=file_name,
        caption=(caption or "").strip() or None,
    )
    db.add(evidence)
    db.flush()
    return evidence


def settle(
    db: Session,
    dispute: BookingDispute,
    *,
    resolution: str,
    note: str,
    resolved_by_user_id,
) -> BookingDispute:
    """Record how an administrator decided the case.

    Called by the admin controller *after* it has moved the booking and, for
    `completed`, released the hold. Deliberately does not move money itself:
    one path to the escrow, and it is not this one.
    """

    if dispute.status != "open":
        raise DisputeError("This dispute has already been settled.")
    if resolution not in ("completed", "cancelled"):
        raise DisputeError("A dispute resolves to completed or cancelled.")

    dispute.status = "resolved"
    dispute.resolution = resolution
    dispute.resolution_note = (note or "").strip() or None
    dispute.resolved_by_user_id = resolved_by_user_id
    dispute.resolved_at = datetime.now(UTC)
    return dispute


def withdraw(db: Session, dispute: BookingDispute) -> BookingDispute:
    """The customer no longer wants to pursue it.

    Kept rather than deleted: a complaint that was raised and dropped is part
    of the booking's history, and a provider who was accused and cleared has
    an interest in the record saying so.
    """

    if dispute.status != "open":
        raise DisputeError("This dispute has already been settled.")

    dispute.status = "withdrawn"
    dispute.resolved_at = datetime.now(UTC)
    return dispute
