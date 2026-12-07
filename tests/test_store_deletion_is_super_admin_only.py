"""Only a super admin may delete a shop.

Deletion is irreversible for the vendor and takes their whole catalogue off the
site, so it sits above the per-feature admin bands rather than inside the
"stores" one. An admin with stores access can suspend; only a super admin can
close.

These assert the dependency wired to the routes, not a comment claiming it.
"""

from __future__ import annotations

from app.core.admin_permissions import require_super_admin
from app.main import app


def _route(method: str, path: str):
    for route in app.routes:
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set()):
            return route
    raise AssertionError(f"{method} {path} is not registered")


def _dependency_names(route) -> set[str]:
    return {
        getattr(d.call, "__name__", "")
        for d in route.dependant.dependencies
    } | {
        getattr(p.depends.dependency, "__name__", "")
        for p in route.dependant.path_params + route.dependant.query_params
        if getattr(p, "depends", None)
    }


def _guards(route) -> set[str]:
    """Every dependency the route resolves, however it was declared."""
    found = set()
    stack = [route.dependant]
    while stack:
        dep = stack.pop()
        name = getattr(dep.call, "__name__", None)
        if name:
            found.add(name)
        stack.extend(dep.dependencies)
    return found


def test_deleting_a_shop_requires_a_super_admin():
    assert require_super_admin.__name__ in _guards(_route("DELETE", "/api/admin/stores/{store_id}"))


def test_restoring_a_shop_requires_a_super_admin():
    assert require_super_admin.__name__ in _guards(
        _route("POST", "/api/admin/stores/{store_id}/restore")
    )


def test_suspending_is_still_open_to_a_stores_admin():
    """Suspension is reversible and routine; it should not need a super admin."""
    guards = _guards(_route("PATCH", "/api/admin/stores/{store_id}/status"))
    assert require_super_admin.__name__ not in guards
