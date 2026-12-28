"""Staging keeps its email instead of sending it.

Staging has no working mail delivery, so a tester who signed up could never
read the verification code. Outside production every transactional email is
stored here (the latest 500) and read back from the admin "Email outbox" page.
Production never stores mail: `outbox_is_active` is false whenever the box
could be the one real customers use.

Stored in Postgres, not Redis: staging's API has no Redis.
"""

from __future__ import annotations

import logging
import re

from sqlalchemy import delete, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.email_outbox import OutboxEmail

logger = logging.getLogger(__name__)

OUTBOX_LIMIT = 500
_CODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def outbox_is_active() -> bool:
    return settings.outbox_is_active


def store_text(*, phone_number: str, message: str) -> None:
    """A text message staging kept instead of sending."""
    store_email(to_email=phone_number, to_name=None, subject=f"Text message: {message[:80]}",
                text_content=message, html_content="")


def store_email(*, to_email: str, to_name: str | None, subject: str, text_content: str, html_content: str) -> None:
    code = _CODE.search(text_content or "")
    # Its own session: senders are called from many places, some mid-transaction,
    # and keeping a mail must never commit or roll back the caller's work.
    with SessionLocal() as db:
        db.add(OutboxEmail(to_email=to_email, to_name=to_name, subject=subject[:255],
                           code=code.group(1) if code else None,
                           text_content=text_content or "", html_content=html_content or ""))
        db.flush()
        keep = select(OutboxEmail.id).order_by(OutboxEmail.created_at.desc()).limit(OUTBOX_LIMIT)
        db.execute(delete(OutboxEmail).where(OutboxEmail.id.not_in(keep)))
        db.commit()


def list_emails(*, to: str | None = None, limit: int = 100) -> list[dict]:
    with SessionLocal() as db:
        statement = select(OutboxEmail).order_by(OutboxEmail.created_at.desc()).limit(limit)
        wanted = (to or "").strip().lower()
        if wanted:
            statement = statement.where(OutboxEmail.to_email.ilike(f"%{wanted}%"))
        return [
            {
                "id": str(row.id),
                "to_email": row.to_email,
                "to_name": row.to_name,
                "subject": row.subject,
                "code": row.code,
                "text": row.text_content,
                "html": row.html_content,
                "created_at": row.created_at.isoformat(),
            }
            for row in db.scalars(statement).all()
        ]
