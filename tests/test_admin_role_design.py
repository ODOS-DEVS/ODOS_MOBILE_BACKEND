"""The built-in administrator roles, held to the design they are supposed to be.

Each of these started as a defect found in the shipped role set:

  * Forty-two of ninety-six permissions belonged to no role, so the only way to
    perform them was Super Admin or `migrated_admin` and its eighty-seven
    permissions. A role set that cannot run the business does not produce least
    privilege; it produces one role that everybody gets.
  * Finance Manager could read the refund ledger but could not approve a refund,
    see a transaction or approve a payout. Vendor Manager could not open the
    identity documents it approves vendors on. Marketing Manager could not
    publish its own campaign. Order Manager could not cancel an order.
  * Marketing and Content both held `promotions.create` and `promotions.update`,
    so one campaign had two owners.
  * `approve` and `process` were separate permissions throughout the catalogue
    and no role distinguished them, so whoever authorised money also sent it.
  * Analyst -- "holds no permission that changes a business record" -- carried
    `orders.view_customer_details` and `delivery.view_proof`.

They are written against the seed rather than the database so they fail in CI
when someone edits the design, not after a deploy.
"""

from __future__ import annotations

import pytest

from app.core.admin_permission_catalogue import ALL_CODES, SENSITIVE_CODES
from app.services.admin_rbac_seed import (
    DELIBERATELY_UNASSIGNED,
    RECOMMENDED_ROLES,
    SHARED_WRITES,
)


def _codes(spec: dict) -> set[str]:
    codes = spec["codes"]() if callable(spec["codes"]) else set(spec["codes"])
    return codes | set(spec.get("sensitive", ()))


ROLES = {spec["slug"]: _codes(spec) for spec in RECOMMENDED_ROLES}
#: Permissions that change a record.
#:
#: `view*` is excluded as read access, and so is `export`: writing a CSV of
#: figures you may already look at alters nothing. Exports are governed as data
#: egress instead -- the customer and vendor ones are sensitive and sit on
#: `DELIBERATELY_UNASSIGNED` -- and two roles both exporting the same report is
#: not the ownership clash these tests are looking for.
MUTATING_CODES = {
    code
    for code in ALL_CODES
    if not code.split(".", 1)[1].startswith("view")
    and not code.endswith(".export")
    and not code.startswith("dashboard.")
}


def test_every_permission_has_an_owner_or_is_deliberately_unassigned():
    """No silent orphans. A permission nobody can hold is a feature nobody can use."""
    owned = set().union(*ROLES.values())
    orphans = ALL_CODES - owned - DELIBERATELY_UNASSIGNED
    assert orphans == set(), (
        f"{len(orphans)} permissions belong to no role and are not on the "
        f"deliberately-unassigned list: {sorted(orphans)}"
    )


def test_the_unassigned_list_is_honest():
    """Nothing may sit on that list while a role also grants it."""
    owned = set().union(*ROLES.values())
    contradictions = DELIBERATELY_UNASSIGNED & owned
    assert contradictions == set(), (
        f"{sorted(contradictions)} are listed as deliberately unassigned but a role holds them"
    )
    assert DELIBERATELY_UNASSIGNED <= ALL_CODES


def test_no_two_roles_own_the_same_write():
    """Reads may overlap freely; writes may not.

    Two roles able to change one thing is how a campaign gets edited out from
    under the person who built it, and how an audit trail stops answering "who
    was responsible for this".
    """
    clashes = {}
    for code in MUTATING_CODES:
        holders = sorted(slug for slug, codes in ROLES.items() if code in codes)
        if len(holders) > 1 and set(holders) != SHARED_WRITES.get(code):
            clashes[code] = holders
    assert clashes == {}, f"writes owned by more than one role: {clashes}"


def test_shared_writes_are_exactly_what_is_declared():
    """The exception list must describe reality, and stay about dispatch."""
    for code, holders in SHARED_WRITES.items():
        actual = {slug for slug, codes in ROLES.items() if code in codes}
        assert actual == holders, f"{code}: declared {sorted(holders)}, held by {sorted(actual)}"
    assert set(SHARED_WRITES) == {"delivery.assign", "delivery.update_status"}


def test_the_dispatcher_cannot_touch_pricing_zones_or_riders():
    dispatcher = ROLES["dispatcher"]
    assert {"delivery.view", "delivery.assign", "delivery.update_status"} <= dispatcher
    for code in ("delivery.manage_settings", "delivery.manage_personnel", "delivery.export"):
        assert code not in dispatcher


def test_the_delivery_manager_holds_every_delivery_permission():
    delivery_codes = {code for code in ALL_CODES if code.startswith("delivery.")}
    assert delivery_codes <= ROLES["delivery_manager"]


def test_approving_money_and_sending_it_are_different_roles():
    """Separation of duties, the reason `approve` and `process` both exist."""
    for approve, process in (
        ("finance.approve_refunds", "finance.process_refunds"),
        ("payouts.approve", "payouts.process"),
    ):
        both = [s for s, codes in ROLES.items() if approve in codes and process in codes]
        assert both == [], (
            f"{both} can both authorise and execute the same payment ({approve} + {process})"
        )

    assert "finance.approve_refunds" in ROLES["finance_manager"]
    assert "payouts.approve" in ROLES["finance_manager"]
    assert "finance.process_refunds" in ROLES["treasury_officer"]
    assert "payouts.process" in ROLES["treasury_officer"]


@pytest.mark.parametrize(
    "slug,code",
    [
        ("finance_manager", "finance.approve_refunds"),
        ("finance_manager", "finance.view_transactions"),
        ("vendor_manager", "vendors.view_sensitive_documents"),
        ("vendor_manager", "stores.suspend"),
        ("order_manager", "orders.cancel"),
        ("order_manager", "orders.decide_cancellation"),
        ("marketing_manager", "promotions.publish"),
        ("product_manager", "products.delete"),
        ("delivery_manager", "delivery.manage_settings"),
        ("moderation_manager", "reviews.delete"),
        ("support_manager", "users.suspend"),
        ("admin_manager", "admins.assign_roles"),
        ("compliance_officer", "audit_log.view"),
        ("market_manager", "markets.create"),
    ],
    ids=lambda v: v.replace(".", "_"),
)
def test_each_role_can_finish_its_own_job(slug, code):
    """The specific permission each role was missing when this was written."""
    assert code in ROLES[slug], f"{slug} cannot {code}, which is the job"


def test_the_analyst_cannot_change_anything():
    """The role's own description is the specification."""
    writes = ROLES["analyst"] & MUTATING_CODES
    assert writes == set(), f"the read-only role holds writes: {sorted(writes)}"


def test_the_analyst_cannot_identify_customers():
    """Aggregates do not require knowing who bought what."""
    for code in ("orders.view_customer_details", "delivery.view_proof"):
        assert code not in ROLES["analyst"]


def test_content_does_not_author_campaigns():
    """Marketing owns promotions; Content reads them to build pages around."""
    assert "promotions.view" in ROLES["content_manager"]
    for code in ("promotions.create", "promotions.update", "promotions.publish"):
        assert code not in ROLES["content_manager"]
        assert code in ROLES["marketing_manager"]


def test_administrator_management_is_separable_from_running_the_business():
    """Admin Manager grants access to finance without being able to use it."""
    admin_mgr = ROLES["admin_manager"]
    assert "admins.assign_roles" in admin_mgr
    for forbidden in ("payouts.approve", "payouts.process", "orders.view", "users.view"):
        assert forbidden not in admin_mgr


def test_compliance_reads_and_changes_nothing():
    """An auditor who can edit the records is not an auditor."""
    writes = ROLES["compliance_officer"] & MUTATING_CODES
    assert writes == set(), f"compliance holds writes: {sorted(writes)}"
    assert "audit_log.view" in ROLES["compliance_officer"]


def test_sensitive_permissions_are_declared_not_smuggled():
    """A sensitive code may only arrive through the role's `sensitive` list."""
    for spec in RECOMMENDED_ROLES:
        plain = spec["codes"]() if callable(spec["codes"]) else set(spec["codes"])
        undeclared = (plain & SENSITIVE_CODES) - set(spec.get("sensitive", ()))
        assert undeclared == set(), (
            f"{spec['slug']} carries undeclared sensitive permissions: {sorted(undeclared)}"
        )


def test_every_role_can_reach_the_dashboard():
    """Without `dashboard.view` the admin UI has nothing to render."""
    for slug, codes in ROLES.items():
        assert "dashboard.view" in codes, f"{slug} cannot open the dashboard"


def test_the_migration_and_the_seed_describe_the_same_roles():
    """A migrated database and a fresh one must end up identical.

    `seed_default_roles` tops up a role only when it creates it, so the
    redesign reaches existing databases through a migration carrying its own
    copy of the target permissions. Two copies drift: the next person to add a
    permission to a role here would leave every migrated deployment without it,
    and nothing would say so.
    """
    import importlib.util
    from pathlib import Path

    path = Path("alembic/versions/f8g9h0_realign_admin_roles.py")
    spec = importlib.util.spec_from_file_location("_realign_migration", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    # Later migrations grant on top of this one; apply them in order so the
    # comparison is with what a migrated database actually ends up holding.
    later_path = Path("alembic/versions/x6y7z8_resources_hub.py")
    later_spec = importlib.util.spec_from_file_location("_resources_migration", later_path)
    assert later_spec and later_spec.loader
    later = importlib.util.module_from_spec(later_spec)
    later_spec.loader.exec_module(later)

    differences = {}
    # Roles added after the realignment are not in its TARGET: on an existing
    # database the startup seed creates them fresh, with every permission (it
    # tops up only roles it creates), so there is nothing for a migration to
    # repair and seed and database agree by construction.
    created_by_seed_only = {"dispatcher"}
    for slug in sorted((set(ROLES) - created_by_seed_only) | set(migration.TARGET)):
        seeded = ROLES.get(slug, set())
        migrated = later.granted_alongside_guides(migration.TARGET.get(slug, set()))
        if seeded != migrated:
            differences[slug] = {
                "seed_only": sorted(seeded - migrated),
                "migration_only": sorted(migrated - seeded),
            }
    assert differences == {}, f"seed and migration disagree: {differences}"

    # The words as well as the permissions. `_ensure_role` sets a role's name
    # and description only when it creates it, so on an existing database the
    # migration is the only thing that can correct them -- and a role whose
    # description contradicts what it can do is worse than one with no
    # description. Finance Manager said "approving refunds and payouts are
    # separate permissions you grant deliberately" while holding both.
    for spec in RECOMMENDED_ROLES:
        if spec["slug"] in created_by_seed_only:
            continue
        name, description = migration.COPY[spec["slug"]]
        assert name == spec["name"], f"{spec['slug']}: name differs from the seed"
        assert description == spec["description"], (
            f"{spec['slug']}: description differs from the seed"
        )
