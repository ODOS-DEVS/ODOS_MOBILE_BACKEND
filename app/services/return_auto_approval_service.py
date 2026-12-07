"""Approve a return the vendor has not responded to inside their window.

A shopper opening a return used to be able to wait indefinitely. Nothing moved a request
out of "requested" except an admin noticing it, and there was no timer of any kind.

Vendors cannot refuse a refund, so the window is not a decision period. It is time to
arrange collection, contact the shopper, or escalate a suspected abuse. When it expires
ODOS approves the return on the vendor's behalf.

Approving does not pay anything out. "approved" only acknowledges the return and moves it
into the collection flow; money requires the goods to be accounted for, which
apply_return_request_status_change enforces separately. So an expired window costs a
vendor the chance to object, not the money.

A vendor who moves the request to "under_review" has escalated it to ODOS, and this job
never touches that status — which is how the clock is paused on something that looks
fraudulent.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import ReturnRequest
from app.services.return_request_service import (
    ReturnRequestError,
    apply_return_request_status_change,
)

logger = logging.getLogger(__name__)

# Only this one. "under_review" means a human at ODOS has it; everything later is already
# moving. Widening this set would let the job act on requests somebody else is handling.
AUTO_APPROVABLE_FROM = "requested"


def _expired_requests(db: Session, *, now: datetime) -> list[ReturnRequest]:
    cutoff = now - timedelta(hours=settings.return_vendor_response_hours)
    return list(
        db.scalars(
            select(ReturnRequest)
            .options(selectinload(ReturnRequest.order), selectinload(ReturnRequest.order_item))
            .where(
                ReturnRequest.status == AUTO_APPROVABLE_FROM,
                ReturnRequest.created_at <= cutoff,
            )
            .order_by(ReturnRequest.created_at.asc())
        ).all()
    )


def process_return_auto_approvals() -> int:
    """Approve every return whose vendor window has passed. Returns how many moved."""
    db = SessionLocal()
    approved = 0
    try:
        for request in _expired_requests(db, now=datetime.now(UTC)):
            try:
                apply_return_request_status_change(
                    db,
                    str(request.id),
                    status="approved",
                    note=(
                        f"Approved automatically: the seller did not respond within "
                        f"{settings.return_vendor_response_hours} hours."
                    ),
                    refund_amount=None,
                    reviewed_by_user_id=None,
                    actor_role="system",
                )
                approved += 1
            except ReturnRequestError:
                # Raced with a vendor or admin acting on the same request. Theirs wins;
                # the row is no longer in "requested" and this job has nothing to do.
                logger.info("Return request %s was already moved on", request.id)
            except Exception:
                # One bad request must not stop the rest of the batch.
                logger.exception("Failed to auto-approve return request %s", request.id)
    finally:
        db.close()

    if approved:
        logger.info("Auto-approved %s return request(s) past the vendor window", approved)
    return approved
