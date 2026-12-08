"""Refund a cancelled paid order, promptly.

A vendor is settled only when a package is delivered, so a cancelled paid order
never reached them. The money is still ODOS's, and ODOS is the only party that
can give it back — which is why there is no vendor step here and no window to
wait out.

There used to be one. It assumed the vendor would settle the refund themselves
and gave them a day to do it, which made a shopper wait on an action nobody
could take. Refunds are now paid on the next pass.

An admin can still settle one immediately from the admin screen; this is the
floor, not the only route.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models import OrderRefund, User

logger = logging.getLogger(__name__)

#: Only a refund nobody has settled. "processing" means a transfer is already in
#: flight somewhere and must not be paid a second time.
ESCALATABLE_FROM = "pending"


def _outstanding(db: Session, *, now: datetime) -> list[OrderRefund]:
    """Every refund nobody has settled. No waiting period: see the module docstring."""
    return list(
        db.scalars(
            select(OrderRefund)
            .where(OrderRefund.status == ESCALATABLE_FROM)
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

        for refund in _outstanding(db, now=datetime.now(UTC)):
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
        logger.info("Settled %s outstanding refund(s)", settled)
    return settled
