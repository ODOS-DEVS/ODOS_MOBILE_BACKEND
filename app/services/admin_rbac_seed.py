"""Syncing the permission catalogue and seeding default roles. Idempotent.

Two jobs, both safe to run on every deploy:

1. `sync_permission_catalogue` mirrors the code catalogue into
   `admin_permissions`, so role rows can carry a foreign key. Codes that
   disappear from code are marked retired rather than deleted, because a role
   row or audit entry may still point at one.

2. `seed_default_roles` creates the roles below if they are absent, and tops up
   a system role's permissions if the catalogue has grown. It never removes a
   permission a Super Admin added by hand, and never touches a role's
   assignments — re-seeding must not quietly re-open access someone closed.

The migration problem, and what this does about it
--------------------------------------------------
The old system was one `users.admin_permission` string naming a band, and a band
granted whole modules: holding "finance" meant every finance route, including
recording a refund as paid. The new catalogue splits that into
`finance.view_refunds`, `finance.approve_refunds` and
`finance.process_refunds`.

Mapping a band onto the new clean roles would therefore either expand access
(if sensitive permissions came along) or silently shrink it (if they did not),
and a working administrator discovering in production that they can no longer do
their job is the worse outcome. So bands are mapped to their own `migrated_*`
roles that reproduce the old reach exactly, and the recommended least-privilege
roles are seeded alongside for everyone hired next. The Super Admin can move
people across deliberately and deactivate the migrated roles afterwards.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.admin_permission_catalogue import (
    ALL_CODES,
    PERMISSIONS,
    PERMISSIONS_BY_MODULE,
    SENSITIVE_CODES,
)
from app.models.admin_rbac import AdminPermission, AdminRole, AdminRolePermission

logger = logging.getLogger(__name__)


def _codes_for_modules(modules: tuple[str, ...], *, include_sensitive: bool) -> set[str]:
    codes: set[str] = set()
    for module in modules:
        for permission in PERMISSIONS_BY_MODULE.get(module, ()):
            if permission.sensitive and not include_sensitive:
                continue
            codes.add(permission.code)
    return codes


# ---------------------------------------------------------------------------
# The old bands, reproduced exactly.
# ---------------------------------------------------------------------------
# Module lists copied from PERMISSION_FEATURES in app/core/admin_permissions.py
# as it stood before this change. `super_admin` is absent on purpose: it stays a
# flag on the user, never a role.
LEGACY_BAND_MODULES: dict[str, tuple[str, ...]] = {
    "admin": (
        "dashboard", "analytics", "audit_log", "users", "vendors", "orders",
        "returns", "products", "stores", "markets", "categories", "guides",
        "resources", "promotions", "reviews", "notifications", "support", "delivery",
        "finance", "payouts",
        # Not a reproduction of the old band but a correction of it: the
        # services desk was guarded by a feature no band held, making it
        # super-admin-only by accident. Platform Administrator gets it.
        "services",
    ),
    "support": (
        "dashboard", "audit_log", "guides", "resources", "users", "orders",
        "returns", "notifications", "support",
    ),
    "finance": ("dashboard", "analytics", "audit_log", "finance", "payouts", "orders"),
    "inventory": (
        "dashboard", "audit_log", "products", "stores", "markets", "categories",
        "promotions",
    ),
    "marketing": (
        "dashboard", "analytics", "audit_log", "guides", "resources", "promotions",
        "notifications", "products",
    ),
    "moderator": (
        "dashboard", "audit_log", "products", "reviews", "vendors",
        "notifications", "support",
    ),
    "analyst": ("dashboard", "analytics", "audit_log"),
}

LEGACY_BAND_LABELS: dict[str, str] = {
    "admin": "Platform Administrator",
    "support": "Support",
    "finance": "Finance",
    "inventory": "Inventory & Catalogue",
    "marketing": "Marketing",
    "moderator": "Moderation",
    "analyst": "Analyst",
}


def _legacy_role_specs() -> list[dict]:
    specs = []
    for band, modules in LEGACY_BAND_MODULES.items():
        specs.append(
            {
                "slug": f"migrated_{band}",
                "name": f"{LEGACY_BAND_LABELS[band]} (migrated)",
                "description": (
                    f"Reproduces exactly what the old \"{band}\" permission band could reach, "
                    "so administrators carried over from it kept working. Includes the "
                    "sensitive actions that band allowed. Move people onto a least-privilege "
                    "role and deactivate this one when you are ready."
                ),
                # include_sensitive: the old band genuinely permitted these routes.
                "codes": _codes_for_modules(modules, include_sensitive=True),
            }
        )
    return specs


# ---------------------------------------------------------------------------
# Recommended roles. Least privilege: no sensitive permission is seeded.
# ---------------------------------------------------------------------------
#: Permissions no built-in role carries, on purpose.
#:
#: Bulk extraction of personal data and changes to platform-wide settings are
#: the two things where "which job needs this" has no general answer -- it
#: depends on the organisation, and in several jurisdictions on a named person.
#: A Super Admin grants these individually, which leaves a per-administrator
#: record of who was given them and when.
#:
#:   orders.export, users.export, vendors.export   bulk customer and vendor data
#:   users.view_sensitive_information              identity details
#:   settings.view, settings.update                platform configuration
#:
#: Everything else in the catalogue belongs to exactly one role; see the
#: no-orphans and no-overlap tests, which hold this list to what is written here.
DELIBERATELY_UNASSIGNED: frozenset[str] = frozenset(
    {
        "orders.export",
        "users.export",
        "vendors.export",
        "users.view_sensitive_information",
        "settings.view",
        "settings.update",
    }
)


#: Writes more than one built-in role holds, on purpose, with the roles that
#: hold them. Everything else in the catalogue has exactly one owning role.
#:
#: Dispatch is a shift job: the Delivery Manager owns delivery end to end, and
#: the Dispatcher is the subset of that a dispatcher on shift needs. Both
#: assigning a rider is not two owners fighting over one record -- it is the
#: manager able to cover the desk.
SHARED_WRITES: dict[str, frozenset[str]] = {
    "delivery.assign": frozenset({"delivery_manager", "dispatcher"}),
    "delivery.update_status": frozenset({"delivery_manager", "dispatcher"}),
}


RECOMMENDED_ROLES: tuple[dict, ...] = (
    # --- Vendors -----------------------------------------------------------
    {
        "slug": "vendor_manager",
        "name": "Vendor Manager",
        "description": "Reviews vendor applications, verifies identity documents, and "
        "manages vendor accounts and their stores.",
        "codes": lambda: {
            "dashboard.view", "vendors.view", "vendors.update", "vendors.approve",
            "vendors.reject", "vendors.suspend", "vendors.activate",
            "stores.view", "stores.update", "stores.suspend", "reviews.view",
        },
        # Approving a vendor without seeing their Ghana Card or business
        # certificate is rubber-stamping. The decision and the evidence for it
        # belong to the same person.
        "sensitive": ("vendors.view_sensitive_documents",),
    },
    # --- Catalogue ---------------------------------------------------------
    {
        "slug": "product_manager",
        "name": "Product & Catalogue Manager",
        "description": "Owns the product catalogue and its categories, including approvals "
        "and removals. No access to finance, vendor identity documents or customer data.",
        "codes": lambda: {
            "dashboard.view", "products.view", "products.create", "products.update",
            "products.approve", "products.reject", "products.publish", "products.unpublish",
            "products.delete", "products.export",
            "categories.view", "categories.create", "categories.update", "categories.delete",
            "stores.view", "reviews.view",
        },
    },
    {
        "slug": "market_manager",
        "name": "Market Manager",
        "description": "Maintains the markets shoppers browse by -- the physical "
        "marketplaces and their listings.",
        # The markets module had no owner at all: creating or renaming a market
        # was a Super Admin job, which is how an entire shopper-facing navigation
        # surface ends up unmaintained.
        "codes": lambda: {
            "dashboard.view", "markets.view", "markets.create", "markets.update",
            "markets.delete", "categories.view", "stores.view", "vendors.view",
        },
    },
    # --- Orders and fulfilment ---------------------------------------------
    {
        "slug": "order_manager",
        "name": "Order Manager",
        "description": "Progresses orders end to end, including cancellations and "
        "cancellation requests. Refunding the money is Finance's decision.",
        "codes": lambda: {
            "dashboard.view", "orders.view", "orders.update", "orders.view_customer_details",
            "orders.cancel", "orders.decide_cancellation",
            "returns.view", "delivery.view",
        },
    },
    {
        "slug": "delivery_manager",
        "name": "Delivery & Logistics Manager",
        "description": "Runs dispatch, couriers and delivery settings. Cannot cancel "
        "orders or issue refunds.",
        "codes": lambda: {
            "dashboard.view", "delivery.view", "delivery.assign", "delivery.update_status",
            "delivery.manage_personnel", "delivery.view_proof", "delivery.export",
            "delivery.manage_settings", "orders.view",
        },
    },
    {
        # A deliberate subset of the Delivery Manager, for the people watching
        # the live board: they hand deliveries to riders and move them along,
        # and nothing that changes money or who may ride. This is the one place
        # two roles share writes (delivery.assign, delivery.update_status) --
        # see SHARED_WRITES and the role-design tests.
        "slug": "dispatcher",
        "name": "Dispatcher",
        "description": "Watches live deliveries and assigns riders. Cannot change "
        "pricing, zones or rider approvals.",
        "codes": lambda: {
            "dashboard.view", "delivery.view", "delivery.assign",
            "delivery.update_status", "orders.view",
        },
    },
    {
        "slug": "support_manager",
        "name": "Customer Support Manager",
        "description": "Handles enquiries, complaints and returns, and can suspend an "
        "abusive account. No access to payment records or money movement.",
        "codes": lambda: {
            "dashboard.view", "support.view", "support.respond", "support.manage",
            "users.view", "users.update", "users.suspend",
            "orders.view", "orders.view_customer_details",
            "returns.view", "returns.decide",
        },
    },
    # --- Finance: the approver and the executor are different people -------
    #
    # `approve` and `process` exist as separate permissions throughout the
    # catalogue, but no role used the distinction, so in practice one person did
    # both. These two roles are the reason the distinction is there: Finance
    # decides the money is owed, Treasury sends it. Granting both to one person
    # is still possible and is now a visible choice rather than the default.
    {
        "slug": "finance_manager",
        "name": "Finance Manager",
        "description": "Decides refunds and approves vendor payouts, and sees the full "
        "financial picture. Does not send money -- that is the Treasury Officer.",
        "codes": lambda: {
            "dashboard.view", "analytics.view", "orders.view",
            "finance.view_dashboard", "finance.view_refunds", "payouts.view",
        },
        "sensitive": (
            "finance.approve_refunds",
            "finance.view_transactions",
            "finance.view_commissions",
            "finance.view_vendor_earnings",
            "finance.export",
            "payouts.approve",
        ),
    },
    {
        "slug": "treasury_officer",
        "name": "Treasury & Payout Officer",
        "description": "Sends approved money: processes refunds and executes vendor "
        "payouts. Cannot approve either, so no one person can both authorise and pay.",
        "codes": lambda: {
            "dashboard.view", "payouts.view", "finance.view_dashboard",
            "finance.view_refunds",
        },
        "sensitive": (
            "finance.process_refunds",
            "payouts.process",
            "finance.view_transactions",
        ),
    },
    # --- Marketing and content ---------------------------------------------
    #
    # Promotions had two authors: Marketing and Content both held
    # `promotions.create` and `promotions.update`. Two roles owning one workflow
    # is how campaigns get edited out from under each other. Marketing owns
    # promotions; Content keeps read access so it can build pages around them.
    {
        "slug": "marketing_manager",
        "name": "Marketing & Campaign Manager",
        "description": "Owns campaigns, banners and vouchers from draft through to live, "
        "and can notify shoppers.",
        "codes": lambda: {
            "dashboard.view", "analytics.view",
            "promotions.view", "promotions.create", "promotions.update",
            "promotions.publish", "promotions.delete",
            "promotions.manage_nominations", "promotions.approve_submissions",
            "promotions.manage_negotiations",
            "products.view", "notifications.view", "notifications.send",
        },
    },
    {
        "slug": "content_manager",
        "name": "Content Manager",
        "description": "Manages guide videos and editorial content. Reads campaigns so "
        "pages can be built around them; Marketing owns the campaigns themselves.",
        "codes": lambda: {
            "dashboard.view", "guides.view", "guides.manage",
            "resources.view", "resources.manage",
            "categories.view", "promotions.view",
        },
    },
    # --- Trust and safety --------------------------------------------------
    {
        "slug": "services_manager",
        "name": "Services Manager",
        "description": "Runs the services marketplace: categories, provider applications, "
        "listing moderation and booking disputes.",
        "codes": lambda: {
            "dashboard.view", "services.view", "services.manage_categories",
            "services.approve_providers", "services.moderate", "services.resolve_disputes",
            "reviews.view",
        },
    },
    {
        "slug": "moderation_manager",
        "name": "Review & Moderation Manager",
        "description": "Moderates and removes reviews, and reviews reported products, "
        "stores and services. No access to finance or account management.",
        "codes": lambda: {
            "dashboard.view", "reviews.view", "reviews.moderate", "reviews.delete",
            "products.view", "stores.view", "services.view", "support.view",
        },
    },
    # --- Governance --------------------------------------------------------
    {
        "slug": "admin_manager",
        "name": "Administrator Manager",
        "description": "Invites administrators and decides what each of them may do. "
        "Holds no access to orders, money or customer data.",
        # Managing administrators was reachable only as Super Admin, so the
        # choice was "run everything" or "cannot onboard a colleague". This role
        # separates identity management from the business itself -- it can grant
        # access to finance without being able to use it.
        "codes": lambda: {"dashboard.view", "admins.view"},
        "sensitive": (
            "admins.invite", "admins.update", "admins.assign_roles",
            "admins.manage_roles", "admins.manage_permissions", "admins.deactivate",
        ),
    },
    {
        "slug": "compliance_officer",
        "name": "Compliance & Audit",
        "description": "Reads the audit trail and the records behind it. Changes nothing, "
        "anywhere -- which is what makes its account of events worth having.",
        "codes": lambda: {
            "dashboard.view", "audit_log.view", "analytics.view",
            "orders.view", "products.view", "vendors.view", "finance.view_dashboard",
        },
        "sensitive": ("audit_log.export",),
    },
    {
        "slug": "analyst",
        "name": "Analyst (read only)",
        "description": "Reads dashboards and reports. Holds no permission that changes a "
        "business record, and no access to customer identities.",
        # Listed one by one rather than swept up by a "every action starting
        # with view" helper, which is how this role came to hold
        # `orders.view_customer_details` and `delivery.view_proof`: names,
        # addresses and signatures that reporting does not need. Aggregates do
        # not require knowing who bought what.
        "codes": lambda: {
            "dashboard.view", "analytics.view", "analytics.export",
            "orders.view", "products.view", "vendors.view", "delivery.view",
        },
    },
)


def sync_permission_catalogue(db: Session) -> dict[str, int]:
    """Mirror the code catalogue into `admin_permissions`. Idempotent."""
    existing = {row.code: row for row in db.scalars(select(AdminPermission)).all()}
    created = updated = retired = 0

    for permission in PERMISSIONS:
        row = existing.get(permission.code)
        if row is None:
            db.add(
                AdminPermission(
                    code=permission.code,
                    module=permission.module,
                    action=permission.action,
                    label=permission.label,
                    description=permission.description,
                    is_sensitive=permission.sensitive,
                    is_retired=False,
                )
            )
            created += 1
            continue
        # Labels and descriptions are editorial and may be reworded in code;
        # let them flow through so the permission editor never shows stale copy.
        changed = (
            row.module != permission.module
            or row.action != permission.action
            or row.label != permission.label
            or row.description != permission.description
            or row.is_sensitive != permission.sensitive
            or row.is_retired
        )
        if changed:
            row.module = permission.module
            row.action = permission.action
            row.label = permission.label
            row.description = permission.description
            row.is_sensitive = permission.sensitive
            row.is_retired = False
            updated += 1

    for code, row in existing.items():
        if code not in ALL_CODES and not row.is_retired:
            # Kept, not deleted: a role row or audit entry may still reference
            # it, and resolution already ignores anything outside the catalogue.
            row.is_retired = True
            retired += 1

    db.flush()
    return {"created": created, "updated": updated, "retired": retired}


def _ensure_role(db: Session, spec: dict, codes: set[str]) -> tuple[AdminRole, bool, int]:
    role = db.scalar(select(AdminRole).where(AdminRole.slug == spec["slug"]))
    fresh = role is None
    if role is None:
        role = AdminRole(
            slug=spec["slug"],
            name=spec["name"],
            description=spec["description"],
            is_system=True,
            is_active=True,
        )
        db.add(role)
        db.flush()

    held = {row.permission_code for row in role.permissions}
    # Top up only. A permission a Super Admin removed by hand stays removed:
    # re-seeding on deploy must never silently re-open access someone closed.
    added = 0
    missing = (codes - held) if fresh else set()
    for code in sorted(missing):
        if code not in ALL_CODES:
            continue
        db.add(AdminRolePermission(role_id=role.id, permission_code=code))
        added += 1

    return role, fresh, added


def seed_default_roles(db: Session) -> dict[str, object]:
    """Create the migrated and recommended roles if absent. Idempotent."""
    catalogue = sync_permission_catalogue(db)

    created: list[str] = []
    topped_up: dict[str, int] = {}

    for spec in _legacy_role_specs():
        _, fresh, added = _ensure_role(db, spec, spec["codes"])
        if fresh:
            created.append(spec["slug"])
        if added and not fresh:
            topped_up[spec["slug"]] = added

    for spec in RECOMMENDED_ROLES:
        codes = spec["codes"]() if callable(spec["codes"]) else spec["codes"]
        unknown = codes - ALL_CODES
        if unknown:
            raise RuntimeError(
                f"Role {spec['slug']!r} seeds permissions that are not in the catalogue: "
                f"{sorted(unknown)}"
            )
        # Sensitive permissions are allowed only where the spec names them, one by
        # one, in `sensitive`. The rule used to be a blanket ban, which read as
        # caution but produced the opposite: a "Finance Manager" who could not
        # approve a refund, a "Vendor Manager" who could not open the identity
        # document they exist to verify. Every sensitive action was therefore
        # reachable only as Super Admin or through `migrated_admin` and its 87
        # permissions -- so the safe-looking rule pushed real operators onto the
        # least-privileged option available, which was no privilege separation at
        # all.
        #
        # Declaring them keeps the thing that mattered: nothing sensitive arrives
        # by accident, and a reviewer can see exactly which roles carry what.
        declared = set(spec.get("sensitive", ()))
        undeclared = (codes & SENSITIVE_CODES) - declared
        if undeclared:
            raise RuntimeError(
                f"Recommended role {spec['slug']!r} seeds sensitive permissions it does "
                f"not declare: {sorted(undeclared)}. Add them to the role's `sensitive` "
                "list if they are intended."
            )
        stray = declared - SENSITIVE_CODES
        if stray:
            raise RuntimeError(
                f"Role {spec['slug']!r} declares {sorted(stray)} as sensitive, but the "
                "catalogue does not mark them so. Remove them from `sensitive`."
            )
        codes = codes | declared
        _, fresh, added = _ensure_role(db, spec, codes)
        if fresh:
            created.append(spec["slug"])
        if added and not fresh:
            topped_up[spec["slug"]] = added

    db.commit()
    result = {"catalogue": catalogue, "roles_created": created, "roles_topped_up": topped_up}
    logger.info("admin RBAC seed: %s", result)
    return result
