"""Signing out ends the sign-in on the server, at once, and only that one."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import settings
from app.core.database import get_db
from app.core.security import create_access_token
from app.models import EndedSession
from tests.conftest import requires_db

pytestmark = requires_db

PUSH = "ExponentPushToken[phone]"


@pytest.fixture
def api(db):
    """The real checks on real tokens: nothing about sign-in is stubbed."""
    from app.main import app

    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)


def _sign_in(user) -> dict:
    return {"Authorization": f"Bearer {create_access_token(str(user.id), token_version=user.token_version or 0)}"}


def _me(api, headers) -> int:
    return api.get("/api/auth/me", headers=headers).status_code


def test_a_signed_out_token_stops_at_once_and_the_other_phone_stays(api, make_user):
    user = make_user()
    phone, laptop = _sign_in(user), _sign_in(user)
    assert (_me(api, phone), _me(api, laptop)) == (200, 200)
    assert api.post("/api/auth/logout", headers=phone).status_code == 200
    assert (_me(api, phone), _me(api, laptop)) == (401, 200)
    # Twice, with nothing, or with rubbish: signed out is signed out.
    for headers in (phone, {}, {"Authorization": "Bearer nonsense"}):
        assert api.post("/api/auth/logout", headers=headers).status_code == 200
    assert _me(api, laptop) == 200


def test_respelling_the_signature_does_not_bring_it_back(api, make_user):
    """The last character carries spare bits, so other spellings also verify."""
    headers = _sign_in(make_user())
    api.post("/api/auth/logout", headers=headers)
    token = headers["Authorization"].removeprefix("Bearer ")
    for last in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_":
        assert _me(api, {"Authorization": f"Bearer {token[:-1]}{last}"}) == 401


def test_tokens_from_before_this_release_can_be_ended_too(api, make_user):
    user = make_user()

    def old(minutes):
        now = datetime.now(UTC) - timedelta(minutes=minutes)
        claims = {"sub": str(user.id), "iat": now, "exp": now + timedelta(days=1), "typ": "access", "tv": 0}
        return {"Authorization": f"Bearer {jwt.encode(claims, settings.secret_key, settings.jwt_algorithm)}"}

    first, second = old(5), old(1)
    api.post("/api/auth/logout", headers=first)
    assert (_me(api, first), _me(api, second)) == (401, 200)


def test_pushes_stop_with_the_phone_that_asked_for_them(api, db, make_user):
    user = make_user()
    phone, laptop = _sign_in(user), _sign_in(user)
    assert api.post(
        "/api/notifications/push-token", headers=phone, json={"expo_push_token": PUSH}
    ).status_code == 200
    api.post("/api/auth/logout", headers=laptop)
    db.refresh(user)
    assert user.expo_push_token == PUSH
    api.post("/api/auth/logout", headers=phone)
    db.refresh(user)
    assert user.expo_push_token is None and user.push_session_key is None


def test_an_expired_sign_in_still_stops_its_pushes_and_leaves_no_row(api, db, make_user):
    from app.core.security import session_key

    user = make_user()
    now = datetime.now(UTC)
    claims = {
        "sub": str(user.id), "iat": now - timedelta(days=8), "exp": now - timedelta(days=1),
        "typ": "access", "tv": 0, "jti": "gone",
    }
    user.expo_push_token, user.push_session_key = PUSH, session_key(claims)
    db.flush()
    token = jwt.encode(claims, settings.secret_key, settings.jwt_algorithm)
    assert api.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    db.refresh(user)
    assert user.expo_push_token is None
    assert db.scalar(select(EndedSession).where(EndedSession.user_id == user.id)) is None


def test_signing_out_everywhere_ends_every_phone_and_takes_a_rider_offline(api, db, make_user):
    from app.models import Courier

    user = make_user("courier")
    courier = Courier(user_id=user.id, vehicle_type="motorbike", is_online=True, status="active")
    db.add(courier)
    db.flush()
    phone, lost = _sign_in(user), _sign_in(user)
    assert api.post("/api/auth/logout-all", headers=phone).status_code == 200
    assert (_me(api, phone), _me(api, lost)) == (401, 401)
    db.refresh(user)
    db.refresh(courier)
    assert not courier.is_online
    assert _me(api, _sign_in(user)) == 200
    assert api.post("/api/auth/logout-all").status_code == 401


def test_only_the_rider_app_takes_a_rider_offline_and_only_with_a_live_sign_in(api, db, make_user):
    from app.models import Courier

    user = make_user("courier")
    courier = Courier(user_id=user.id, vehicle_type="motorbike", is_online=True, status="active")
    db.add(courier)
    db.flush()
    browser, phone = _sign_in(user), _sign_in(user)

    def online_after(headers, **body):
        api.post("/api/auth/logout", headers=headers, json=body or None)
        db.refresh(courier)
        return courier.is_online

    assert online_after(browser)
    # Ended already, so it can't be used to knock them offline later.
    assert online_after(browser, rider_offline=True)
    assert not online_after(phone, rider_offline=True)


def test_a_socket_with_a_signed_out_token_is_refused(api, db, make_user, monkeypatch):
    from contextlib import nullcontext

    from app.routes import realtime

    class Same:
        def __getattr__(self, name):
            return getattr(db, name)

        def close(self):
            nullcontext()

    monkeypatch.setattr(realtime, "SessionLocal", Same)
    headers = _sign_in(make_user())
    token = headers["Authorization"].removeprefix("Bearer ")
    assert realtime._resolve_websocket_user_id(token) is not None
    api.post("/api/auth/logout", headers=headers)
    assert realtime._resolve_websocket_user_id(token) is None


def test_only_the_connections_of_that_sign_in_are_closed():
    from app.services.realtime_service import RealtimeConnectionManager

    class Socket:
        closed = None

        async def accept(self):
            pass

        async def close(self, code, reason):
            self.closed = code

    async def go():
        manager = RealtimeConnectionManager()
        manager.bind_loop(asyncio.get_running_loop())
        phone, laptop, stranger = Socket(), Socket(), Socket()
        await manager.connect("u", phone, "phone")
        await manager.connect("u", laptop, "laptop")
        await manager.connect("other", stranger, "phone")
        await asyncio.to_thread(manager.close_session_sync, "u", "phone")
        await asyncio.sleep(0.05)
        assert (phone.closed, laptop.closed, stranger.closed) == (4401, None, None)
        await asyncio.to_thread(manager.close_user_sync, "u")
        await asyncio.sleep(0.05)
        assert laptop.closed == 4401 and stranger.closed is None
        assert "u" not in manager._connections and list(manager._sessions) == [stranger]

    asyncio.run(go())
