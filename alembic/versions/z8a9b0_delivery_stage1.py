"""Delivery stage 1: vendor delivery mode, zones and rider pay, rider standing,
richer rider applications, and vendor rider invitations.

Revision ID: z8a9b0deliverystage1
Revises: y7z8a9searchalerts

Additive only, and every new NOT NULL column carries a server default, so
existing rows are valid the moment the column appears:

* stores            delivery_mode ('own'), hybrid_fallback_minutes (10),
                    odos_delivery_since
* delivery_zones    new -- rider pay rates per area
* deliveries        zone_id, distance_km, rider_pay_amount,
                    rider_pay_breakdown, fleet ('odos')
* couriers          status ('active'), suspended_reason/at/by
* vendor_rider_invites new
* courier_applications licence fields, vehicle photo, invite_id

String states are guarded with CHECK constraints rather than new native Postgres
enums: ALTER TYPE ... ADD VALUE cannot run inside a transaction on older
servers and has already cost this codebase a migration of its own (see the note
in app/models/delivery.py).

Existing `own`-mode behaviour is unchanged by this migration: every store
defaults to `own`, which is exactly today's flow.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "z8a9b0deliverystage1"
down_revision = "y7z8a9searchalerts"
branch_labels = None
depends_on = None


def _money(name: str, *, nullable: bool = False, default: str | None = None) -> sa.Column:
    return sa.Column(
        name,
        sa.Numeric(10, 2),
        nullable=nullable,
        server_default=default,
    )


def upgrade() -> None:
    # --- stores ------------------------------------------------------------
    op.add_column(
        "stores",
        sa.Column("delivery_mode", sa.String(16), nullable=False, server_default="own"),
    )
    op.add_column(
        "stores",
        sa.Column("hybrid_fallback_minutes", sa.Integer(), nullable=False, server_default="10"),
    )
    op.add_column(
        "stores",
        sa.Column("odos_delivery_since", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "ck_stores_delivery_mode", "stores", "delivery_mode IN ('own', 'odos', 'hybrid')"
    )
    op.create_check_constraint(
        "ck_stores_hybrid_fallback_minutes",
        "stores",
        "hybrid_fallback_minutes BETWEEN 2 AND 120",
    )

    # --- delivery_zones ----------------------------------------------------
    op.create_table(
        "delivery_zones",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("region", sa.String(120), nullable=True),
        sa.Column("city", sa.String(120), nullable=True),
        sa.Column("center_latitude", sa.Float(), nullable=False),
        sa.Column("center_longitude", sa.Float(), nullable=False),
        sa.Column("radius_km", sa.Numeric(6, 2), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
        _money("rider_base_pay"),
        _money("rider_per_km"),
        _money("rider_min_pay"),
        _money("busy_bonus", default="0"),
        sa.Column("busy_active", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column(
            "created_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("radius_km > 0", name="ck_delivery_zones_radius_positive"),
        sa.CheckConstraint(
            "center_latitude BETWEEN -90 AND 90 AND center_longitude BETWEEN -180 AND 180",
            name="ck_delivery_zones_center_on_earth",
        ),
        sa.CheckConstraint(
            "rider_base_pay >= 0 AND rider_per_km >= 0 AND rider_min_pay >= 0 AND busy_bonus >= 0",
            name="ck_delivery_zones_pay_not_negative",
        ),
    )
    op.create_index(
        "uq_delivery_zones_one_active_default",
        "delivery_zones",
        ["is_default"],
        unique=True,
        postgresql_where=sa.text("is_active AND is_default"),
    )

    # --- deliveries ----------------------------------------------------------
    op.add_column(
        "deliveries",
        sa.Column(
            "zone_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("delivery_zones.id", ondelete="SET NULL", name="fk_deliveries_zone_id"),
            nullable=True,
        ),
    )
    op.create_index("ix_deliveries_zone_id", "deliveries", ["zone_id"])
    op.add_column("deliveries", sa.Column("distance_km", sa.Numeric(7, 2), nullable=True))
    op.add_column("deliveries", _money("rider_pay_amount", nullable=True))
    op.add_column(
        "deliveries",
        sa.Column("rider_pay_breakdown", postgresql.JSONB(), nullable=True),
    )
    op.add_column(
        "deliveries",
        sa.Column("fleet", sa.String(8), nullable=False, server_default="odos"),
    )
    op.create_check_constraint(
        "ck_deliveries_fleet", "deliveries", "fleet IN ('odos', 'vendor')"
    )

    # --- couriers --------------------------------------------------------------
    op.add_column(
        "couriers",
        sa.Column("status", sa.String(12), nullable=False, server_default="active"),
    )
    op.add_column("couriers", sa.Column("suspended_reason", sa.String(255), nullable=True))
    op.add_column(
        "couriers", sa.Column("suspended_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "couriers",
        sa.Column(
            "suspended_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "users.id", ondelete="SET NULL", name="fk_couriers_suspended_by_user_id"
            ),
            nullable=True,
        ),
    )
    op.create_check_constraint(
        "ck_couriers_status", "couriers", "status IN ('active', 'suspended')"
    )

    # --- vendor_rider_invites ----------------------------------------------------
    op.create_table(
        "vendor_rider_invites",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "vendor_id",
            sa.String(50),
            sa.ForeignKey("stores.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("full_name", sa.String(160), nullable=False),
        sa.Column("phone_number", sa.String(30), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="pending"),
        sa.Column(
            "accepted_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'accepted', 'revoked')",
            name="ck_vendor_rider_invites_status",
        ),
    )
    op.create_index("ix_vendor_rider_invites_vendor_id", "vendor_rider_invites", ["vendor_id"])
    op.create_index(
        "ix_vendor_rider_invites_phone_number", "vendor_rider_invites", ["phone_number"]
    )
    op.create_index(
        "uq_vendor_rider_invites_pending_phone",
        "vendor_rider_invites",
        ["vendor_id", "phone_number"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    # --- courier_applications ------------------------------------------------------
    op.add_column(
        "courier_applications", sa.Column("licence_number", sa.String(60), nullable=True)
    )
    op.add_column(
        "courier_applications",
        sa.Column("licence_document_url", sa.String(500), nullable=True),
    )
    op.add_column(
        "courier_applications", sa.Column("licence_expires_at", sa.Date(), nullable=True)
    )
    op.add_column(
        "courier_applications", sa.Column("vehicle_photo_url", sa.String(500), nullable=True)
    )
    op.add_column(
        "courier_applications",
        sa.Column(
            "invite_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "vendor_rider_invites.id",
                ondelete="SET NULL",
                name="fk_courier_applications_invite_id",
            ),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_courier_applications_invite_id", "courier_applications", type_="foreignkey"
    )
    for column in (
        "invite_id",
        "vehicle_photo_url",
        "licence_expires_at",
        "licence_document_url",
        "licence_number",
    ):
        op.drop_column("courier_applications", column)

    op.drop_index("uq_vendor_rider_invites_pending_phone", table_name="vendor_rider_invites")
    op.drop_index("ix_vendor_rider_invites_phone_number", table_name="vendor_rider_invites")
    op.drop_index("ix_vendor_rider_invites_vendor_id", table_name="vendor_rider_invites")
    op.drop_table("vendor_rider_invites")

    op.drop_constraint("ck_couriers_status", "couriers", type_="check")
    op.drop_constraint("fk_couriers_suspended_by_user_id", "couriers", type_="foreignkey")
    for column in ("suspended_by_user_id", "suspended_at", "suspended_reason", "status"):
        op.drop_column("couriers", column)

    op.drop_constraint("ck_deliveries_fleet", "deliveries", type_="check")
    op.drop_index("ix_deliveries_zone_id", table_name="deliveries")
    op.drop_constraint("fk_deliveries_zone_id", "deliveries", type_="foreignkey")
    for column in ("fleet", "rider_pay_breakdown", "rider_pay_amount", "distance_km", "zone_id"):
        op.drop_column("deliveries", column)

    op.drop_index("uq_delivery_zones_one_active_default", table_name="delivery_zones")
    op.drop_table("delivery_zones")

    op.drop_constraint("ck_stores_hybrid_fallback_minutes", "stores", type_="check")
    op.drop_constraint("ck_stores_delivery_mode", "stores", type_="check")
    for column in ("odos_delivery_since", "hybrid_fallback_minutes", "delivery_mode"):
        op.drop_column("stores", column)
