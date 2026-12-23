"""Staging keeps its email instead of sending it.

Staging has no working mail delivery, so a tester who signed up could never
read the verification code. Outside production every transactional email is
stored here (the latest 500, for a week) and read back from the admin
"Email outbox" page. Production never stores mail: `outbox_is_active` is false
whenever the box could be the one real customers use.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import UTC, datetime

from app.core.config import settings
from app.core.redis_client import get_redis

logger = logging.getLogger(__name__)

OUTBOX_KEY = "odos:email_outbox"
OUTBOX_LIMIT = 500
OUTBOX_TTL_SECONDS = 7 * 24 * 3600
_CODE = re.compile(r"(?<!\d)(\d{6})(?!\d)")


def outbox_is_active() -> bool:
    if settings.environment_is_production:
        return False
    return settings.email_outbox_enabled or settings.coolify_branch.strip().lower() == "staging"


def store_email(*, to_email: str, to_name: str | None, subject: str, text_content: str, html_content: str) -> None:
    code = _CODE.search(text_content or "")
    record = {
        "id": uuid.uuid4().hex,
        "to_email": to_email,
        "to_name": to_name,
        "subject": subject,
        "code": code.group(1) if code else None,
        "text": text_content,
        "html": html_content,
        "created_at": datetime.now(UTC).isoformat(),
    }
    client = get_redis()
    if client is None:
        # Still lets the tester through: the code is in the API's logs.
        logger.warning("Email outbox has no Redis; email to %s: %s | code=%s", to_email, subject, record["code"])
        return
    pipe = client.pipeline()
    pipe.lpush(OUTBOX_KEY, json.dumps(record))
    pipe.ltrim(OUTBOX_KEY, 0, OUTBOX_LIMIT - 1)
    pipe.expire(OUTBOX_KEY, OUTBOX_TTL_SECONDS)
    pipe.execute()


def list_emails(*, to: str | None = None, limit: int = 100) -> list[dict]:
    client = get_redis()
    if client is None:
        return []
    wanted = (to or "").strip().lower()
    out: list[dict] = []
    for raw in client.lrange(OUTBOX_KEY, 0, OUTBOX_LIMIT - 1):
        try:
            record = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if wanted and wanted not in (record.get("to_email") or "").lower():
            continue
        out.append(record)
        if len(out) >= limit:
            break
    return out
