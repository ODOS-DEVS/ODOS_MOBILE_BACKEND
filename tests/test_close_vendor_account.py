"""Closing a vendor's account closes their shop with it.

Two separate actions an admin had to remember to do in the right order meant a
shop could outlive its owner's account — still listed, with nobody able to sign
in and run it.

The blockers are the same ones a person deleting their own account must clear.
An admin does not get to skip them: an undelivered order or an unpaid balance is
an obligation that outlives whoever is asking, and deleting the account would
strand a shopper or keep money that is not ODOS's.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.controllers.admin import account_closure as closure


class _Db:
    def __init__(self, target=None, stores=()):
        self._target, self._stores = target, list(stores)
        self.committed = False

    def get(self, _model, _id):
        return self._target

    def scalars(self, _statement):
        return SimpleNamespace(all=lambda: self._stores)

    def commit(self):
        self.committed = True

    def flush(self):
        pass


def _user(uid=None):
    return SimpleNamespace(id=uid or uuid.uuid4())


def _store(status="active"):
    return SimpleNamespace(id=f"store-{uuid.uuid4().hex[:6]}", status=status, deleted_at=None)


def _wire(monkeypatch, *, blockers=()):
    monkeypatch.setattr(closure, "deletion_blockers", lambda _db, _u: list(blockers))
    deleted = []
    monkeypatch.setattr(closure, "delete_account", lambda _db, u: deleted.append(u.id))
    return deleted


def test_the_account_and_its_shops_close_together(monkeypatch):
    deleted = _wire(monkeypatch)
    target, shop = _user(), _store()

    result = closure.close_vendor_account(_Db(target, [shop]), _user(), target.id)

    assert deleted == [target.id]
    assert result["stores_closed"] == [shop.id]
    assert shop.status == "deleted"


def test_money_owed_stops_the_whole_thing(monkeypatch):
    """Not the account, not the shop. Both obligations survive the request."""
    _wire(monkeypatch, blockers=["Your wallet still holds 240.00."])
    target, shop = _user(), _store()

    with pytest.raises(HTTPException) as raised:
        closure.close_vendor_account(_Db(target, [shop]), _user(), target.id)

    assert raised.value.status_code == 409
    assert "blockers" in raised.value.detail
    assert shop.status == "active", "the shop must survive a refused closure"


def test_every_blocker_is_returned_at_once(monkeypatch):
    """One at a time, with a fresh refusal each round, is how an admin gives up."""
    _wire(monkeypatch, blockers=["Two orders are still out for delivery.", "Wallet holds 10.00."])
    target = _user()

    with pytest.raises(HTTPException) as raised:
        closure.close_vendor_account(_Db(target, []), _user(), target.id)

    assert len(raised.value.detail["blockers"]) == 2


def test_an_already_deleted_shop_does_not_abort_the_closure(monkeypatch):
    deleted = _wire(monkeypatch)
    target = _user()
    gone, live = _store(status="deleted"), _store()

    result = closure.close_vendor_account(_Db(target, [gone, live]), _user(), target.id)

    assert result["stores_closed"] == [live.id]
    assert deleted == [target.id]


def test_an_admin_cannot_delete_themselves(monkeypatch):
    _wire(monkeypatch)
    admin = _user()

    with pytest.raises(HTTPException) as raised:
        closure.close_vendor_account(_Db(admin, []), admin, admin.id)
    assert raised.value.status_code == 400


def test_an_unknown_user_is_a_404(monkeypatch):
    _wire(monkeypatch)
    with pytest.raises(HTTPException) as raised:
        closure.close_vendor_account(_Db(None, []), _user(), uuid.uuid4())
    assert raised.value.status_code == 404


def test_closing_an_account_is_super_admin_only():
    from app.core.admin_permissions import require_super_admin
    from app.main import app

    route = next(
        r for r in app.routes
        if getattr(r, "path", None) == "/api/admin/users/{user_id}" and "DELETE" in r.methods
    )
    guards, stack = set(), [route.dependant]
    while stack:
        dep = stack.pop()
        if getattr(dep.call, "__name__", None):
            guards.add(dep.call.__name__)
        stack.extend(dep.dependencies)

    assert require_super_admin.__name__ in guards
