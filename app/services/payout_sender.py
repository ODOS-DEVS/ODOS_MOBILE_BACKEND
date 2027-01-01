"""The one person who sends withdrawals by hand.

Paying is done on a phone, outside ODOS. Naming who does it stops two people
paying the same request, and keeps which number each payment left from."""

from __future__ import annotations

import logging
import uuid

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.admin_permissions import list_admins_with_feature
from app.core.config import settings
from app.models import PayoutSettings, User, UserRole
from app.models.payout_settings import PAYOUT_SETTINGS_ID
from app.schemas.payout_sender import PayoutSenderCandidate, PayoutSenderRead, PayoutSenderUpdate
from app.services.admin_rbac import has_permission, is_super_admin

logger = logging.getLogger(__name__)


def _can_pay(db: Session, user: User | None) -> bool:
    return bool(
        user and user.role == UserRole.ADMIN and user.is_active and has_permission(db, user, "payouts.process")
    )


def current_payer(db: Session) -> tuple[User | None, str | None]:
    """The payer and their number's last digits. Someone who can no longer pay
    doesn't count, so withdrawals never wait for a person who has left."""
    saved = db.get(PayoutSettings, PAYOUT_SETTINGS_ID)
    payer = db.get(User, saved.payer_user_id) if saved and saved.payer_user_id else None
    return (payer, saved.number_ending) if _can_pay(db, payer) else (None, None)


def may_pay(payer: User | None, admin: User, owner_id: uuid.UUID | None) -> bool:
    return payer is None or payer.id in (admin.id, owner_id)


def require_payer(db: Session, admin: User, owner_id: uuid.UUID | None) -> str | None:
    """Refuse anyone but the payer, and return the digits the payment left from.

    `owner_id` is whose money it is: the payer's own withdrawal goes to a
    colleague, who pays from a number of their own."""
    payer, ending = current_payer(db)
    if may_pay(payer, admin, owner_id):
        return ending if payer and payer.id == admin.id else None
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail=f"{payer.full_name} pays withdrawals, so only they can mark one as paid.",
    )


def tell_payer(db: Session, approver: User, *, owner_id: uuid.UUID | None, body: str, route: str, target: str) -> None:
    """Let the payer know something is ready, unless they approved it themselves."""
    from app.controllers.notification_controller import create_notification_event

    payer, _ = current_payer(db)
    if payer is None or payer.id in (approver.id, owner_id):
        return
    try:
        create_notification_event(
            db, payer, kind=route, title="Withdrawal ready to pay", body=body, icon="cash-outline",
            accent="neutral", action_label="Open payouts", route_type=route, route_target_id=target,
        )
    except Exception:
        logger.exception("Could not tell %s about a withdrawal to pay", payer.id)


def read_sender(db: Session, admin: User) -> PayoutSenderRead:
    payer, ending = current_payer(db)
    can_edit = is_super_admin(admin)
    return PayoutSenderRead(
        payer_id=payer.id if payer else None,
        payer_name=payer.full_name if payer else None,
        number_ending=ending,
        is_you=bool(payer and payer.id == admin.id),
        automatic_ready=settings.paystack_is_live and settings.paystack_payouts_enabled,
        can_edit=can_edit,
        candidates=[
            PayoutSenderCandidate(id=user.id, name=user.full_name, email=user.email)
            for user in sorted(list_admins_with_feature(db, "payouts"), key=lambda u: u.full_name.lower())
            if _can_pay(db, user)
        ]
        if can_edit
        else [],
    )


def save_sender(db: Session, admin: User, payload: PayoutSenderUpdate) -> PayoutSenderRead:
    from app.services.event_log_service import record_admin_event

    if payload.payer_id and not _can_pay(db, db.get(User, payload.payer_id)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Choose an active administrator who may process payouts.",
        )
    if payload.payer_id and not payload.number_ending:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Enter the last digits of the mobile money number they pay from.",
        )
    saved = db.get(PayoutSettings, PAYOUT_SETTINGS_ID)
    if saved is None:
        saved = PayoutSettings(id=PAYOUT_SETTINGS_ID)
        db.add(saved)
    before = {"payer": str(saved.payer_user_id or ""), "number_ending": saved.number_ending}
    saved.payer_user_id = payload.payer_id
    saved.number_ending = payload.number_ending if payload.payer_id else None
    record_admin_event(
        db,
        admin_user=admin,
        event_type="finance",
        action="payouts.sender_change",
        entity_type="payout_settings",
        entity_id=PAYOUT_SETTINGS_ID,
        before_state=before,
        after_state={"payer": str(saved.payer_user_id or ""), "number_ending": saved.number_ending},
        commit=False,
    )
    db.commit()
    return read_sender(db, admin)
