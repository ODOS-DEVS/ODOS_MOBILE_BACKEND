"""Guessing at many addresses fills a record that must not grow for ever, nor let a locked address go."""

import pytest
from fastapi import HTTPException

from app.controllers import auth_controller as auth


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    now = {"at": 1_000_000.0}
    monkeypatch.setattr(auth, "_login_attempt_state", {})
    monkeypatch.setattr(auth, "_LOGIN_MAX_TRACKED", 50)
    monkeypatch.setattr(auth.time, "time", lambda: now["at"])
    return now


def _fail(email: str, times: int = 1) -> None:
    for _ in range(times):
        auth._register_failed_login(email)


def _locked(email: str) -> bool:
    try:
        auth._check_login_lockout(email)
    except HTTPException:
        return True
    return False


def test_a_flood_of_addresses_neither_grows_nor_unlocks():
    _fail("owner@example.com", 5)
    _fail("nearly@example.com", 4)
    for number in range(500):
        _fail(f"made-up-{number}@example.com")
        assert len(auth._login_attempt_state) <= 50
    assert _locked("owner@example.com")
    _fail("nearly@example.com")
    assert _locked("nearly@example.com"), "four wrong tries are not forgotten to make room"


def test_old_tries_go_first(clock):
    for number in range(50):
        _fail(f"early-{number}@example.com")
    clock["at"] += auth._LOGIN_ATTEMPT_WINDOW_SECONDS + 1
    _fail("late@example.com")
    assert list(auth._login_attempt_state) == ["late@example.com"]
