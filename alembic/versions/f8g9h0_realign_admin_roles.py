"""Realign the built-in administrator roles with what the jobs actually need.

`seed_default_roles` tops up a role only when it creates it -- deliberately, so
that re-seeding on deploy can never silently re-open access a Super Admin closed
by hand. That protection also means a redesign of the built-in roles reaches new
databases only. This migration applies it to existing ones, once, explicitly.

What was wrong
--------------
Forty-two of the ninety-six permissions belonged to no built-in role, so the
only ways to perform them were Super Admin or `migrated_admin` and its eighty-
seven permissions. The roles that did exist could not finish their own work:

  * Finance Manager could read the refund ledger but not approve a refund, see a
    transaction, or approve a payout.
  * Order Manager could not cancel an order or decide a cancellation request.
  * Vendor Manager could not open the identity documents it approves vendors on.
  * Marketing Manager could not publish the campaign it had just built.
  * Nobody at all could manage markets, administrators, or the audit trail.

A role set that cannot run the business is not cautious; it is how every
operator ends up on the one role that can do everything.

What changes
------------
Roles gain the permissions their job requires, including sensitive ones where
the job genuinely needs them -- each declared by name in the role's spec.

Four roles are added: Market Manager, Treasury & Payout Officer, Administrator
Manager, and Compliance & Audit.

Two separations are introduced deliberately:

  * Finance approves; Treasury pays. `approve` and `process` were already
    distinct permissions that no role distinguished.
  * Marketing owns promotions; Content reads them. Both previously held
    `promotions.create` and `promotions.update`.

Permissions are removed from two roles. `analyst` loses
`orders.view_customer_details` and `delivery.view_proof` -- customer names,
addresses and signatures that reporting does not need -- and `content_manager`
loses `promotions.create` and `promotions.update`. These are the only removals,
and both narrow access rather than widening it.

Custom roles are untouched. Roles a Super Admin has edited are still updated,
because the point here is to repair a shipped design rather than to preserve
every local adjustment to it; the audit trail records the change either way.

Revision ID: f8g9h0adminroles
Revises: e7f8g9onerequest
"""

from sqlalchemy import text

from alembic import op

revision = "f8g9h0adminroles"
down_revision = "e7f8g9onerequest"
branch_labels = None
depends_on = None


#: slug -> the complete set of permissions the role should hold afterwards.
#: Mirrors RECOMMENDED_ROLES in app/services/admin_rbac_seed.py, which is the
#: source this was written from and the thing to change first.
TARGET: dict[str, set[str]] = {
    "vendor_manager": {
        "dashboard.view", "vendors.view", "vendors.update", "vendors.approve",
        "vendors.reject", "vendors.suspend", "vendors.activate",
        "stores.view", "stores.update", "stores.suspend", "reviews.view",
        "vendors.view_sensitive_documents",
    },
    "product_manager": {
        "dashboard.view", "products.view", "products.create", "products.update",
        "products.approve", "products.reject", "products.publish", "products.unpublish",
        "products.delete", "products.export",
        "categories.view", "categories.create", "categories.update",
        "categories.delete", "stores.view", "reviews.view",
    },
    "market_manager": {
        "dashboard.view", "markets.view", "markets.create", "markets.update",
        "markets.delete", "categories.view", "stores.view", "vendors.view",
    },
    "order_manager": {
        "dashboard.view", "orders.view", "orders.update", "orders.view_customer_details",
        "orders.cancel", "orders.decide_cancellation", "returns.view", "delivery.view",
    },
    "delivery_manager": {
        "dashboard.view", "delivery.view", "delivery.assign", "delivery.update_status",
        "delivery.manage_personnel", "delivery.view_proof", "delivery.export",
        "delivery.manage_settings", "orders.view",
    },
    "support_manager": {
        "dashboard.view", "support.view", "support.respond", "support.manage",
        "users.view", "users.update", "users.suspend",
        "orders.view", "orders.view_customer_details", "returns.view", "returns.decide",
    },
    "finance_manager": {
        "dashboard.view", "analytics.view", "orders.view",
        "finance.view_dashboard", "finance.view_refunds", "payouts.view",
        "finance.approve_refunds", "finance.view_transactions", "finance.view_commissions",
        "finance.view_vendor_earnings", "finance.export", "payouts.approve",
    },
    "treasury_officer": {
        "dashboard.view", "payouts.view", "finance.view_dashboard", "finance.view_refunds",
        "finance.process_refunds", "payouts.process", "finance.view_transactions",
    },
    "marketing_manager": {
        "dashboard.view", "analytics.view", "promotions.view", "promotions.create",
        "promotions.update", "promotions.publish", "promotions.delete",
        "promotions.manage_nominations", "promotions.approve_submissions",
        "promotions.manage_negotiations", "products.view",
        "notifications.view", "notifications.send",
    },
    "content_manager": {
        "dashboard.view", "guides.view", "guides.manage",
        "categories.view", "promotions.view",
    },
    "services_manager": {
        "dashboard.view", "services.view", "services.manage_categories",
        "services.approve_providers", "services.moderate", "services.resolve_disputes",
        "reviews.view",
    },
    "moderation_manager": {
        "dashboard.view", "reviews.view", "reviews.moderate", "reviews.delete",
        "products.view", "stores.view", "services.view", "support.view",
    },
    "admin_manager": {
        "dashboard.view", "admins.view", "admins.invite", "admins.update",
        "admins.assign_roles", "admins.manage_roles", "admins.manage_permissions",
        "admins.deactivate",
    },
    "compliance_officer": {
        "dashboard.view", "audit_log.view", "analytics.view", "orders.view",
        "products.view", "vendors.view", "finance.view_dashboard", "audit_log.export",
    },
    "analyst": {
        "dashboard.view", "analytics.view", "analytics.export",
        "orders.view", "products.view", "vendors.view", "delivery.view",
    },
}

#: slug -> (name, description), mirroring RECOMMENDED_ROLES.
#:
#: Carried here because `_ensure_role` sets a role's name and description only
#: when it creates it. Without this the permissions would be realigned while the
#: text describing them stayed as shipped -- and that text is what a Super Admin
#: reads when deciding who to put on a role. Finance Manager would have gone on
#: saying "approving refunds and payouts are separate permissions you grant
#: deliberately" while holding both, which is worse than saying nothing.
COPY: dict[str, tuple[str, str]] = {
    "vendor_manager": (
        "Vendor Manager",
        "Reviews vendor applications, verifies identity documents, and manages vendor "
        "accounts and their stores."
    ),
    "product_manager": (
        "Product & Catalogue Manager",
        "Owns the product catalogue and its categories, including approvals and removals. "
        "No access to finance, vendor identity documents or customer data."
    ),
    "market_manager": (
        "Market Manager",
        "Maintains the markets shoppers browse by -- the physical marketplaces and their "
        "listings."
    ),
    "order_manager": (
        "Order Manager",
        "Progresses orders end to end, including cancellations and cancellation requests. "
        "Refunding the money is Finance's decision."
    ),
    "delivery_manager": (
        "Delivery & Logistics Manager",
        "Runs dispatch, couriers and delivery settings. Cannot cancel orders or issue "
        "refunds."
    ),
    "support_manager": (
        "Customer Support Manager",
        "Handles enquiries, complaints and returns, and can suspend an abusive account. No "
        "access to payment records or money movement."
    ),
    "finance_manager": (
        "Finance Manager",
        "Decides refunds and approves vendor payouts, and sees the full financial picture. "
        "Does not send money -- that is the Treasury Officer."
    ),
    "treasury_officer": (
        "Treasury & Payout Officer",
        "Sends approved money: processes refunds and executes vendor payouts. Cannot "
        "approve either, so no one person can both authorise and pay."
    ),
    "marketing_manager": (
        "Marketing & Campaign Manager",
        "Owns campaigns, banners and vouchers from draft through to live, and can notify "
        "shoppers."
    ),
    "content_manager": (
        "Content Manager",
        "Manages guide videos and editorial content. Reads campaigns so pages can be built "
        "around them; Marketing owns the campaigns themselves."
    ),
    "services_manager": (
        "Services Manager",
        "Runs the services marketplace: categories, provider applications, listing "
        "moderation and booking disputes."
    ),
    "moderation_manager": (
        "Review & Moderation Manager",
        "Moderates and removes reviews, and reviews reported products, stores and services. "
        "No access to finance or account management."
    ),
    "admin_manager": (
        "Administrator Manager",
        "Invites administrators and decides what each of them may do. Holds no access to "
        "orders, money or customer data."
    ),
    "compliance_officer": (
        "Compliance & Audit",
        "Reads the audit trail and the records behind it. Changes nothing, anywhere -- "
        "which is what makes its account of events worth having."
    ),
    "analyst": (
        "Analyst (read only)",
        "Reads dashboards and reports. Holds no permission that changes a business record, "
        "and no access to customer identities."
    ),
}


NEW_ROLES = {
    "market_manager": (
        "Market Manager",
        "Maintains the markets shoppers browse by -- the physical marketplaces "
        "and their listings.",
    ),
    "treasury_officer": (
        "Treasury & Payout Officer",
        "Sends approved money: processes refunds and executes vendor payouts. "
        "Cannot approve either, so no one person can both authorise and pay.",
    ),
    "admin_manager": (
        "Administrator Manager",
        "Invites administrators and decides what each of them may do. Holds no "
        "access to orders, money or customer data.",
    ),
    "compliance_officer": (
        "Compliance & Audit",
        "Reads the audit trail and the records behind it. Changes nothing, "
        "anywhere -- which is what makes its account of events worth having.",
    ),
}


def upgrade() -> None:
    bind = op.get_bind()

    known = {
        row[0]
        for row in bind.execute(text("SELECT code FROM admin_permissions")).all()
    }

    # A database whose catalogue is still empty has never run the application,
    # so there is no shipped role set here to repair. `seed_default_roles`
    # creates all fifteen roles correctly at startup, from the same definitions
    # this migration mirrors.
    #
    # Returning early matters rather than being tidy: the inserts below would
    # create the four new roles with no permissions -- `wanted` is intersected
    # with a catalogue that does not exist yet -- and `_ensure_role` tops up
    # only roles it creates itself, so the seed would then skip them as already
    # present. They would stay empty permanently. Caught by migrating an empty
    # database and finding four roles holding nothing.
    if not known:
        return

    for slug, (name, description) in NEW_ROLES.items():
        bind.execute(
            text(
                "INSERT INTO admin_roles (id, slug, name, description, is_system, is_active, "
                "created_at, updated_at) "
                "VALUES (gen_random_uuid(), :slug, :name, :description, true, true, now(), now()) "
                "ON CONFLICT (slug) DO NOTHING"
            ),
            {"slug": slug, "name": name, "description": description},
        )

    for slug, codes in TARGET.items():
        role_id = bind.execute(
            text("SELECT id FROM admin_roles WHERE slug = :slug"), {"slug": slug}
        ).scalar()
        if role_id is None:
            # A deployment that never seeded this role. Nothing to realign.
            continue

        name, description = COPY[slug]
        bind.execute(
            text(
                "UPDATE admin_roles SET name = :name, description = :description, "
                "updated_at = now() WHERE id = :role_id"
            ),
            {"name": name, "description": description, "role_id": role_id},
        )

        # Only codes the catalogue actually has: a permission added to the seed
        # after this migration was written must not become an orphan row here.
        wanted = codes & known
        held = {
            row[0]
            for row in bind.execute(
                text(
                    "SELECT permission_code FROM admin_role_permissions "
                    "WHERE role_id = :role_id"
                ),
                {"role_id": role_id},
            ).all()
        }

        for code in sorted(wanted - held):
            bind.execute(
                text(
                    "INSERT INTO admin_role_permissions (id, role_id, permission_code) "
                    "VALUES (gen_random_uuid(), :role_id, :code)"
                ),
                {"role_id": role_id, "code": code},
            )

        for code in sorted(held - wanted):
            bind.execute(
                text(
                    "DELETE FROM admin_role_permissions "
                    "WHERE role_id = :role_id AND permission_code = :code"
                ),
                {"role_id": role_id, "code": code},
            )


def downgrade() -> None:
    # The four new roles go; the realigned permissions on pre-existing roles do
    # not come back. Restoring them would mean re-creating a state in which a
    # Finance Manager cannot approve a refund, which is not a state worth being
    # able to return to -- and any role a Super Admin has since edited would be
    # overwritten by the attempt.
    bind = op.get_bind()
    for slug in NEW_ROLES:
        role_id = bind.execute(
            text("SELECT id FROM admin_roles WHERE slug = :slug"), {"slug": slug}
        ).scalar()
        if role_id is None:
            continue
        bind.execute(
            text("DELETE FROM admin_user_roles WHERE role_id = :role_id"),
            {"role_id": role_id},
        )
        bind.execute(
            text("DELETE FROM admin_role_permissions WHERE role_id = :role_id"),
            {"role_id": role_id},
        )
        bind.execute(
            text("DELETE FROM admin_roles WHERE id = :role_id"), {"role_id": role_id}
        )
