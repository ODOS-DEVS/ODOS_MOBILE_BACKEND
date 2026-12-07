"""Settle a refund the vendor left past their window.

A cancelled paid order owes the shopper money. The vendor is told, and has
`return_vendor_response_hours` to pay it themselves — not to decide, because a
refund cannot be refused, but so the shopper is not left waiting on someone
else's admin.

When the window passes ODOS pays it, into the shopper's ODOS wallet, using the
same settlement path a vendor or an admin would. The seller centre tells vendors
exactly this is going to happen; without this job that countdown would be a
promise nothing kept.

The money comes out of the vendor's settlement either way. Which is the point:
the window changes who presses the button and how long the shopper waits, not
who pays.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import OrderRefund, User

logger = logging.getLogger(__name__)

#: Only a refund nobody has settled. "processing" means a transfer is already in
#: flight somewhere and must not be paid a second time.
ESCALATABLE_FROM = "pending"


def _expired(db: Session, *, now: datetime) -> list[OrderRefund]:
    cutoff = now - timedelta(hours=settings.return_vendor_response_hours)
    return list(
        db.scalars(
            select(OrderRefund)
            .where(OrderRefund.status == ESCALATABLE_FROM, OrderRefund.created_at <= cutoff)
            .order_by(OrderRefund.created_at.asc())
        ).all()
    )


def _system_actor(db: Session) -> User | None:
    """Whoever is recorded as settling this. Any admin will do; none is fine too."""
    return db.scalar(select(User).where(User.admin_permission == "super_admin").limit(1))


def process_refund_escalations() -> int:
    """Settle every refund past the vendor window. Returns how many were paid."""
    from app.controllers.order_cancellation_controller import settle_refund_to_wallet

    db = SessionLocal()
    settled = 0
    try:
        actor = _system_actor(db)
        if actor is None:
            # Nothing to attribute the action to. Better to leave the refunds for a
            # human than to record money moving with no actor against it.
            logger.warning("No admin account to attribute refund escalations to; skipping")
            return 0

        for refund in _expired(db, now=datetime.now(UTC)):
            try:
                settle_refund_to_wallet(db, actor, refund.id, actor_role="system")
                settled += 1
            except HTTPException as exc:
                # 409: someone settled it first. 422: it cannot go to a wallet and
                # needs a person. Neither is this job's problem to force.
                logger.info("Refund %s not escalated (%s)", refund.id, exc.detail)
            except Exception:
                # One bad refund must not strand the rest of the batch.
                logger.exception("Failed to escalate refund %s", refund.id)
    finally:
        db.close()

    if settled:
        logger.info("Settled %s refund(s) past the vendor window", settled)
    return settled
