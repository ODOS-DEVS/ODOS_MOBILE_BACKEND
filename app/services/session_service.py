"""Ending sign-ins, at once and on every connection they hold open."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import jwt
from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.auth import assert_session_token_payload, session_was_ended
from app.core.security import decode_access_token, session_key
from app.models import Courier, EndedSession, User
from app.services.realtime_service import realtime_manager


def end_session(db: Session, token: str | None, *, rider_offline: bool = False) -> None:
    """Sign out the phone or browser holding this token, and nothing else.

    Quiet about a token that means nothing: whoever sent it is signed out either
    way. An expired one still counts, because its phone may be getting pushes.

    `rider_offline` comes from the rider app, where signing out also means no
    more offers. A shopping browser signing out leaves the rider online.
    """
    if not token:
        return
    try:
        payload = decode_access_token(token, allow_expired=True)
        assert_session_token_payload(payload)
        user_id = uuid.UUID(payload["sub"])
        expires_at = datetime.fromtimestamp(payload["exp"], UTC)
    except (jwt.InvalidTokenError, HTTPException, KeyError, TypeError, ValueError):
        return

    user = db.scalar(select(User).where(User.id == user_id).with_for_update())
    if user is None:
        return
    key, now = session_key(payload), datetime.now(UTC)
    working = (
        expires_at > now
        and user.is_active
        and int(payload.get("tv") or 0) == int(user.token_version or 0)
        and not session_was_ended(db, payload)
    )
    if working:
        if rider_offline:
            db.execute(update(Courier).where(Courier.user_id == user_id).values(is_online=False))
        db.execute(
            pg_insert(EndedSession)
            .values(session_key=key, user_id=user_id, expires_at=expires_at)
            .on_conflict_do_nothing(index_elements=["session_key"])
        )
    # A push token from before sign-ins were remembered could be this phone's.
    # The app registers again when it opens, so clearing it costs little.
    if user.push_session_key in (key, None):
        user.expo_push_token = user.push_session_key = None
    if user.rider_push_session_key in (key, None):
        user.rider_push_token = user.rider_push_session_key = None
    db.execute(delete(EndedSession).where(EndedSession.expires_at < now))
    db.commit()
    realtime_manager.close_session_sync(str(user_id), key)


def end_all_sessions(db: Session, user: User) -> None:
    """Sign this person out everywhere, this device included."""
    user = db.scalar(
        select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True)
    )
    user.token_version = int(user.token_version or 0) + 1
    user.forget_phones()
    for courier in db.scalars(select(Courier).where(Courier.user_id == user.id)):
        courier.is_online = False
    db.commit()
    realtime_manager.close_user_sync(str(user.id))
