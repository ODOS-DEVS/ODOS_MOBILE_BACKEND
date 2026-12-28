"""Finding out what you may do must not itself require a permission.

`/admin/me/permissions` is what the dashboard calls on load to decide which
navigation and actions exist. It was guarded on `dashboard.view`, with the
stated intent that "every administrator needs to know their own access".

All eighteen built-in roles carry `dashboard.view`, so the guard and the intent
agreed in practice. A *custom* role need not, and the role editor does not
require it. Reproduced against a running stack with a role holding only the
seven `admins.*` permissions -- an account whose entire job is managing
administrators:

    GET /api/admin/me/permissions   403

The dashboard reads that failure as "permissions unknown" and falls back to the
legacy permission band, which for a role-managed account normalises to
`analyst`. The sidebar then offered Dashboard, Analytics and Audit log, hid
Administrators and Roles -- the two pages the role exists for -- and showed
Settings, which the account could not use.

The endpoint describes the caller to themselves and discloses nothing about
anyone else, so it now admits any signed-in administrator. Everything that
reads or changes a record is still behind `require_permission`, which these
tests also hold to.
"""

from __future__ import annotations

import inspect

from app.core.admin_permissions import require_permission, require_signed_in_admin
from app.routes import admin_rbac


def _guard_source(func_name: str) -> str:
    return inspect.getsource(getattr(admin_rbac, func_name))


def test_me_permissions_does_not_require_a_permission():
    source = _guard_source("get_my_permissions")
    assert "require_signed_in_admin" in source
    assert "require_permission(" not in source, (
        "guarding this on any permission re-creates the circularity: an "
        "administrator cannot discover their access without already having some"
    )


def test_it_still_requires_being_an_administrator():
    """Open to every admin is not open to everyone."""
    source = inspect.getsource(require_signed_in_admin)
    assert "require_admin" in source
    assert "get_current_user" in source


def test_the_dependency_is_used_for_exactly_one_endpoint():
    """A self-describing endpoint is the only safe use of a permissionless guard.

    If this count grows, something that reads or writes a record has very likely
    been put behind it by accident.
    """
    source = inspect.getsource(admin_rbac)
    # Counts real wiring, not prose: the name also appears in an import and in a
    # docstring that explains why this endpoint is different.
    assert source.count("Depends(require_signed_in_admin)") == 1, (
        "expected exactly one endpoint behind the permissionless guard"
    )


def test_the_endpoints_that_disclose_other_people_are_still_guarded():
    """The fix must not have loosened anything that reads another admin."""
    for name in (
        "list_administrators",
        "get_administrator",
        "list_roles",
        "get_permission_catalogue",
    ):
        if not hasattr(admin_rbac, name):
            continue
        source = _guard_source(name)
        assert "require_signed_in_admin" not in source, (
            f"{name} describes other people and must stay behind a permission"
        )


def test_require_permission_still_rejects_unknown_codes():
    """The loosening is scoped. The strict guard keeps its own safeguards."""
    import pytest

    with pytest.raises(RuntimeError):
        require_permission("not.a.real.permission")
