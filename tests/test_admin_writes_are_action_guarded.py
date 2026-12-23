"""Every admin write is guarded on the action, not just the module.

`require_admin_feature("products")` answers "may this person reach the products
area". `require_permission("products.approve")` answers "may this person approve
a product". Only the second is a useful answer for a request that changes
something, and only thirteen of the ninety-six catalogue permissions were
checked that way.

Holding any permission in a module grants the whole module at the coarse guard,
so within a module the fine-grained permissions decided nothing. Reproduced on a
running stack with an account on the Analyst role -- described as holding "no
permission that changes a business record", and holding `products.view`:

    PATCH /api/admin/products/{id}/status   {"status": "active"}   ->   200

A read-only account approved a pending product and put it on sale. It now
answers 403 and the product stays pending.

This test reads the routing table rather than any list kept by hand, so a new
write endpoint added behind a module guard fails here rather than shipping.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SOURCE = Path("app/routes/admin.py").read_text()

#: Guards that are legitimately coarse on a write, with the reason.
ALLOWED_COARSE = {
    # Deleting a shop or vendor account is irreversible; it sits above the
    # per-feature bands entirely.
    "RequireSuperAdmin",
    "require_super_admin",
    # PATCH /auth/me edits the caller's own name, phone and avatar. Like
    # /me/permissions it is about the caller and nobody else, so requiring a
    # permission to change your own display name would only mean some
    # administrators cannot.
    "get_current_user",
    # PATCH /payouts/withdrawals/{request_id} serves every withdrawal decision
    # through one endpoint, so the permission it needs depends on the status in
    # the body -- `payouts.approve` to decide, `payouts.process` to send money.
    # A dependency cannot read the body, so the split lives in
    # `_require_payout_permission_for`, which
    # test_the_payout_endpoint_splits_approve_from_process holds to.
    "RequirePayoutsAdmin",
}


def _write_handlers() -> list[tuple[str, str, str]]:
    """(method, path, guard) for every mutating route in the admin router.

    Two shapes of decorator, both of which this has had to learn the hard way:

    Reads only within each handler's own signature, up to the line that closes
    it. An earlier version scanned on until it found a `Require...` annotation,
    which for a handler guarded by an inline `Depends(...)` meant picking up the
    guard belonging to the *next* route and reporting it against this one.

    And the path may sit on the line after `@router.post(`. Requiring it on the
    same line silently skipped nine write handlers -- among them
    `PATCH /payouts/withdrawals/{request_id}`, where an administrator holding
    `payouts.approve` but deliberately not `payouts.process` was able to mark a
    withdrawal paid. A test that cannot see a route cannot protect it, so the
    count assertion below is what keeps this honest.
    """
    found = []
    lines = SOURCE.splitlines()
    for index, line in enumerate(lines):
        route = re.match(r'@router\.(post|patch|put|delete)\(\s*(?:"([^"]+)")?', line)
        if not route:
            continue
        method = route.group(1).upper()
        path = route.group(2)
        guard = None
        for probe in lines[index + 1 : index + 45]:
            if path is None:
                literal = re.match(r'\s*"([^"]+)"', probe)
                if literal:
                    path = literal.group(1)
                continue
            if re.match(r"^\):", probe):
                break
            alias = re.search(r": (Require\w+)[,)]", probe)
            if alias:
                guard = alias.group(1)
                break
            inline = re.search(r"Depends\((require_\w+|get_current_user)\)", probe)
            if inline:
                guard = inline.group(1)
                break
        if path and guard:
            found.append((method, path, guard))
    return found


def _is_action_guard(guard: str) -> bool:
    """Whether the alias resolves to require_permission rather than a module."""
    pattern = rf"^{re.escape(guard)} = Annotated\[\s*User,\s*Depends\(\s*require_permission"
    return bool(re.search(pattern, SOURCE, re.MULTILINE))


def test_the_routing_table_was_actually_read():
    """Guards against this file quietly passing because its regex matched nothing."""
    handlers = _write_handlers()
    assert len(handlers) > 45, f"only found {len(handlers)} write handlers; the parse is wrong"

    # Multi-line decorators specifically -- the shape the first version of this
    # parser could not see at all.
    assert [p for _, p, _ in handlers if "merchandising-campaigns" in p], (
        "handlers whose decorator spans several lines are not being parsed"
    )


@pytest.mark.parametrize(
    "method,path,guard",
    _write_handlers(),
    ids=lambda v: str(v).replace("/", "_"),
)
def test_each_write_is_guarded_on_an_action(method, path, guard):
    if guard in ALLOWED_COARSE:
        return
    assert _is_action_guard(guard), (
        f"{method} {path} is guarded by {guard}, which is a module-level check. "
        "Anyone holding any permission in that module may perform this write — "
        "including a role that holds only the module's view permission."
    )


def test_the_product_status_route_is_not_reachable_with_view_alone():
    """The specific regression: the endpoint an Analyst used to approve a product."""
    handlers = {(m, p): g for m, p, g in _write_handlers()}
    guard = handlers.get(("PATCH", "/products/{product_id}/status"))
    assert guard == "RequireProductStatus", f"guard is {guard}"
    assert _is_action_guard(guard)
    assert "products.view" not in SOURCE.split("RequireProductStatus = ")[1][:400]


def test_the_payout_endpoint_splits_approve_from_process():
    """The one coarse guard that is allowed, and the check that replaces it.

    Deciding a vendor is owed money and actually sending it are different jobs.
    With only the module guard, an administrator holding `payouts.approve` and
    not `payouts.process` marked a withdrawal `paid` and got HTTP 200 -- the
    separation existed in the role definitions and nowhere else.
    """
    from app.controllers.wallet_controller import PAYOUT_DECISION_PERMISSIONS

    assert PAYOUT_DECISION_PERMISSIONS["approved"] == "payouts.approve"
    assert PAYOUT_DECISION_PERMISSIONS["rejected"] == "payouts.approve"
    assert PAYOUT_DECISION_PERMISSIONS["paid"] == "payouts.process"
    assert PAYOUT_DECISION_PERMISSIONS["processing"] == "payouts.process"

    approve = {s for s, c in PAYOUT_DECISION_PERMISSIONS.items() if c == "payouts.approve"}
    process = {s for s, c in PAYOUT_DECISION_PERMISSIONS.items() if c == "payouts.process"}
    assert approve & process == set(), "a status cannot need both permissions"

    controller = Path("app/controllers/wallet_controller.py").read_text()
    assert "_require_payout_permission_for(db, current_user, payload.status)" in controller
