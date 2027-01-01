import asyncio
import contextlib
import uuid

import jwt
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from starlette.websockets import WebSocketState

from app.core.auth import session_was_ended
from app.core.database import SessionLocal
from app.core.security import decode_access_token, session_key
from app.models import User
from app.services.realtime_service import realtime_manager

router = APIRouter(tags=["realtime"])


def _session_key_of(token: str) -> str | None:
    try:
        return session_key(decode_access_token(token))
    except jwt.InvalidTokenError:
        return None


def _resolve_websocket_user_id(token: str | None) -> uuid.UUID | None:
    """Validate the JWT signature/purpose. One DB lookup happens separately,
    once per connect (not per message), to catch a token that's since been
    revoked — see _is_token_revoked below."""
    if not token:
        return None

    try:
        payload = decode_access_token(token)
        # Reject password-reset JWTs (same rule as Bearer auth).
        if payload.get("purpose") or (
            payload.get("typ") and payload.get("typ") != "access"
        ):
            return None
        subject = payload.get("sub")
        if subject is None:
            return None

        user_id = uuid.UUID(subject)
    except (jwt.InvalidTokenError, ValueError):
        return None

    if _is_token_revoked(user_id, payload):
        return None
    return user_id


#: How often an open connection's token is looked at again.
RECHECK_SECONDS = 60


async def _close_when_token_ends(websocket: WebSocket, token: str) -> None:
    """The token is checked on the way in, and a connection can stay open for
    days. Signing out, blocking the account and changing the password close it
    at once (realtime_manager.close_*). This catches what those can't: the token
    running out, and a sign-out that another server process handled."""
    while True:
        await asyncio.sleep(RECHECK_SECONDS)
        try:
            still_good = await asyncio.to_thread(_resolve_websocket_user_id, token)
        except Exception:
            continue  # the database blinked: look again next time
        if still_good is None:
            with contextlib.suppress(Exception):
                await websocket.close(code=4401, reason="Unauthorized")
            return


def _is_token_revoked(user_id: uuid.UUID, payload: dict) -> bool:
    """Mirrors get_current_user's is_active/token_version check — a blocked
    account or a password reset (which bumps token_version) must not keep
    receiving realtime events on an old token, even though this connection
    can't call any mutating API."""
    db = SessionLocal()
    try:
        user = db.get(User, user_id)
        if user is None or not user.is_active:
            return True
        token_version = int(payload.get("tv") or 0)
        if int(getattr(user, "token_version", 0) or 0) != token_version:
            return True
        return session_was_ended(db, payload)
    finally:
        db.close()


@router.websocket("/ws")
async def websocket_events(websocket: WebSocket) -> None:
    token = websocket.query_params.get("token")
    user_id = await asyncio.to_thread(_resolve_websocket_user_id, token) if token else None
    if token and not user_id:
        await websocket.accept()
        await websocket.close(code=4401, reason="Unauthorized")
        return

    connection_id = str(user_id) if user_id else f"public:{uuid.uuid4()}"
    await realtime_manager.connect(connection_id, websocket, _session_key_of(token) if user_id else None)
    # Signed out between the check above and joining the list: that close found
    # nothing to close, so look once more now that it would.
    if user_id and await asyncio.to_thread(_resolve_websocket_user_id, token) is None:
        realtime_manager.disconnect(connection_id, websocket)
        await websocket.close(code=4401, reason="Unauthorized")
        return
    watch = asyncio.create_task(_close_when_token_ends(websocket, token)) if user_id else None
    try:
        await websocket.send_json(
            {
                "type": "connection.ready",
                "payload": {
                    "scope": "authenticated" if user_id else "public",
                    "user_id": str(user_id) if user_id else None,
                },
            }
        )

        while True:
            # The rider app asks, and takes silence to mean the line is dead.
            if await websocket.receive_text() == "ping":
                await websocket.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        if watch is not None:
            watch.cancel()
        realtime_manager.disconnect(connection_id, websocket)
        if websocket.application_state == WebSocketState.CONNECTED:
            with contextlib.suppress(Exception):
                await websocket.close()
