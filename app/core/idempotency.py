"""Idempotency-Key support for create endpoints (A5-R6, UX-015).

A create whose response is lost (dropped connection, timeout) used to make a
second record when the client retried. With an `Idempotency-Key` header, the
first request claims the key; a repeat returns the record the first one made.
A repeat that arrives while the first is still saving gets 409.

Keys live in Redis for 24 h, scoped by user and endpoint. Without Redis (tests,
a dead cache) the header is ignored and creates behave as before.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from typing import TypeVar

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.redis_client import get_redis

logger = logging.getLogger(__name__)

Row = TypeVar("Row")

KEY_TTL_SECONDS = 24 * 60 * 60
CLAIM_TTL_SECONDS = 120
_PENDING = "__pending__"


def _redis_key(scope: str, user_id, key: str) -> str:
    return f"idem:{scope}:{user_id}:{key}"


def _clean(key: str | None) -> str | None:
    key = (key or "").strip()
    if not key:
        return None
    if len(key) > 128:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Idempotency-Key is too long.")
    return key


def claim(scope: str, user_id, key: str | None) -> str | None:
    """Claim a key before creating. Returns the id of the record an earlier
    request with this key already created, or None when this request should
    create it."""
    key = _clean(key)
    if key is None:
        return None
    client = get_redis()
    if client is None:
        return None
    name = _redis_key(scope, user_id, key)
    try:
        if client.set(name, _PENDING, nx=True, ex=CLAIM_TTL_SECONDS):
            return None
        existing = client.get(name)
    except Exception:
        logger.warning("idempotency claim failed for %s", scope, exc_info=True)
        return None
    if isinstance(existing, bytes):
        existing = existing.decode()
    if existing in (None, _PENDING):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This is still being saved. Wait a moment and check again.",
        )
    return existing


def remember(scope: str, user_id, key: str | None, resource_id) -> None:
    key = _clean(key)
    if key is None:
        return
    client = get_redis()
    if client is None:
        return
    try:
        client.set(_redis_key(scope, user_id, key), str(resource_id), ex=KEY_TTL_SECONDS)
    except Exception:
        logger.warning("idempotency remember failed for %s", scope, exc_info=True)


def release(scope: str, user_id, key: str | None) -> None:
    """Drop a claim whose create failed, so the client can retry with it."""
    key = _clean(key)
    if key is None:
        return
    client = get_redis()
    if client is None:
        return
    try:
        if client.get(_redis_key(scope, user_id, key)) in (_PENDING, _PENDING.encode()):
            client.delete(_redis_key(scope, user_id, key))
    except Exception:
        logger.warning("idempotency release failed for %s", scope, exc_info=True)


def create_once(db: Session, model: type[Row], scope: str, user_id, key: str | None, create: Callable[[], Row]) -> Row:
    """`create()`, or the row an earlier request with this key already made.
    For models with a UUID id."""
    earlier = claim(scope, user_id, key)
    if earlier and (row := db.get(model, uuid.UUID(earlier))) is not None:
        return row
    try:
        created = create()
    except Exception:
        release(scope, user_id, key)
        raise
    remember(scope, user_id, key, created.id)
    return created
