"""A password reset has to actually change the password.

`reset_password` hashed whatever was submitted without comparing it to what was
already there, so someone could complete the whole flow -- request a code, read
the email, enter it -- and set the same password back. They would leave believing
they had changed it while the old one still worked, which for a flow people reach
*because* they think they are compromised is the one outcome it must not produce.

The order matters as much as the check: the token is validated first, so an
invalid session is reported as an invalid session rather than telling an attacker
whether a guessed password happened to be right.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.controllers import auth_controller
from app.core.security import hash_password

CURRENT = "OldPassw0rd!"
FRESH = "BrandNewPassw0rd!"


class _Db:
    def __init__(self, user):
        self._user = user
        self.committed = False

    def scalar(self, _statement):
        return self._user

    def add(self, _row):
        pass

    def commit(self):
        self.committed = True

    def refresh(self, _row):
        pass

    def flush(self):
        pass


@pytest.fixture
def user():
    return SimpleNamespace(
        id=uuid.uuid4(),
        email="shopper@example.com",
        hashed_password=hash_password(CURRENT),
        is_active=True,
        is_verified=True,
        token_version=3,
        full_name="A Shopper",
        forget_phones=lambda: None,
    )


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """Notifications and email are not what these tests are about."""
    monkeypatch.setattr(auth_controller, "create_notification_event", lambda *a, **k: None)
    monkeypatch.setattr(auth_controller, "_clear_password_reset_code", lambda _u: None)
    for name in ("send_password_changed_success",):
        if hasattr(auth_controller, name):
            monkeypatch.setattr(auth_controller, name, lambda **k: None)


def _token(user, *, purpose="password_reset", tv=None):
    return {
        "sub": str(user.id),
        "email": user.email,
        "purpose": purpose,
        "tv": user.token_version if tv is None else tv,
    }


def _payload(password):
    return SimpleNamespace(
        email="Shopper@Example.com", reset_token="t", new_password=password
    )


def test_resetting_to_the_current_password_is_refused(user, monkeypatch):
    monkeypatch.setattr(auth_controller, "decode_access_token", lambda _t: _token(user))
    db = _Db(user)

    with pytest.raises(HTTPException) as caught:
        auth_controller.reset_password(db, _payload(CURRENT))

    # 422 rather than 400: clients read a 400 from this endpoint as "the reset
    # session is dead" and send the person back to the code step, which would
    # be a lie here and would waste a token that still works.
    assert caught.value.status_code == 422
    assert "current password" in caught.value.detail.lower()


def test_the_refusal_leaves_the_password_untouched(user, monkeypatch):
    monkeypatch.setattr(auth_controller, "decode_access_token", lambda _t: _token(user))
    before = user.hashed_password
    db = _Db(user)

    with pytest.raises(HTTPException):
        auth_controller.reset_password(db, _payload(CURRENT))

    assert user.hashed_password == before
    assert user.token_version == 3, "a refused reset must not spend the token"
    assert db.committed is False


def test_a_different_password_still_goes_through(user, monkeypatch):
    monkeypatch.setattr(auth_controller, "decode_access_token", lambda _t: _token(user))
    db = _Db(user)

    auth_controller.reset_password(db, _payload(FRESH))

    assert user.hashed_password != hash_password(CURRENT)
    assert user.token_version == 4, "completing a reset spends the token"
    assert db.committed is True


def test_an_invalid_token_is_reported_before_the_password_is_compared(user, monkeypatch):
    """Otherwise the error tells an attacker whether their guess was right."""
    monkeypatch.setattr(
        auth_controller, "decode_access_token", lambda _t: _token(user, purpose="login")
    )
    db = _Db(user)

    with pytest.raises(HTTPException) as caught:
        # The *correct* current password, with a bad token.
        auth_controller.reset_password(db, _payload(CURRENT))

    assert "current password" not in caught.value.detail.lower()
    assert "not valid" in caught.value.detail.lower()


def test_a_spent_token_is_refused_before_the_comparison(user, monkeypatch):
    monkeypatch.setattr(
        auth_controller, "decode_access_token", lambda _t: _token(user, tv=1)
    )
    db = _Db(user)

    with pytest.raises(HTTPException) as caught:
        auth_controller.reset_password(db, _payload(CURRENT))

    assert "already been used" in caught.value.detail.lower()


def test_a_google_only_account_can_set_its_first_password(user, monkeypatch):
    """There is no stored hash to compare with; that used to be a 500."""
    monkeypatch.setattr(auth_controller, "decode_access_token", lambda _t: _token(user))
    user.hashed_password = None
    db = _Db(user)

    auth_controller.reset_password(db, _payload(FRESH))

    assert user.hashed_password
    assert user.token_version == 4
    assert db.committed is True
