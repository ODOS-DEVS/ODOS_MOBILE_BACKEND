"""Every administrator can reach the way in.

Test User 1 was shown "You don't have access to Dashboard" while holding real
access to other desks. The older band scheme granted `dashboard` to all seven
levels; under roles it became an ordinary permission, so a role built by
ticking the desks someone needs -- and nothing else -- left them with a
sidebar full of links and a landing page that refused them.
"""

from __future__ import annotations

from unittest.mock import patch

from app.services.admin_rbac import module_access


class _Db:
    pass


def _modules(held: set[str]) -> frozenset[str]:
    """`module_access` for an administrator holding exactly `held`."""
    with (
        patch("app.services.admin_rbac.is_super_admin", return_value=False),
        patch("app.services.admin_rbac.effective_permissions", return_value=held),
    ):
        return module_access(_Db(), object())


def test_a_desk_admin_keeps_the_dashboard():
    """The regression: real access to one desk, no way to the landing page."""
    modules = _modules({"vendors.view"})
    assert "vendors" in modules
    assert "dashboard" in modules


def test_several_desks_still_keep_it():
    modules = _modules({"vendors.view", "orders.view", "products.view"})
    assert "dashboard" in modules


def test_an_administrator_with_nothing_gets_nothing():
    """Widening the landing page must not hand access to someone with none."""
    assert _modules(set()) == frozenset()


def test_holding_dashboard_view_directly_still_works():
    assert "dashboard" in _modules({"dashboard.view"})


def test_the_real_desks_are_unchanged():
    """Only the landing page is implied; nothing else is."""
    modules = _modules({"vendors.view"})
    assert modules == {"vendors", "dashboard"}, (
        "module access must not grant any desk the administrator was not given"
    )


def test_a_super_admin_gets_every_module():
    from app.core.admin_permission_catalogue import MODULES

    with patch("app.services.admin_rbac.is_super_admin", return_value=True):
        assert module_access(_Db(), object()) == frozenset(MODULES)
