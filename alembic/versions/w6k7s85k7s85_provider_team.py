"""Record who in a business actually does the work.

A one-person trade never needs this. The salon with four stylists and the
cleaning firm with a crew do: until now every booking belonged to "the
business", so a provider looking at tomorrow's diary could not tell who was
going where, and a customer could not be told who to expect.

Team members are deliberately not user accounts. Most staff in these
businesses have no ODOS login and do not want one, and requiring a sign-up
before a provider can write down who works for them would mean nobody uses
the feature. `user_id` is there for the ones who later do have an account.

Both foreign keys are ON DELETE SET NULL rather than CASCADE: deleting a user
must not erase the business's record of who did the work, and removing a team
member must not remove the bookings they were assigned to.

Revision ID: w6k7s85k7s85
Revises: v5j6r74j6r74
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "w6k7s85k7s85"
down_revision = "v5j6r74j6r74"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "provider_team_members",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "store_id",
            sa.String(length=50),
            sa.ForeignKey("stores.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("full_name", sa.String(length=160), nullable=False),
        sa.Column("role_title", sa.String(length=120), nullable=True),
        sa.Column("phone_number", sa.String(length=30), nullable=True),
        sa.Column("email", sa.String(length=255), nullable=True),
        sa.Column("avatar_url", sa.String(length=500), nullable=True),
        sa.Column("specialties", postgresql.ARRAY(sa.String(length=120)), nullable=True),
        sa.Column("is_public", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_provider_team_members_store_id", "provider_team_members", ["store_id"])
    op.create_index(
        "ix_provider_team_members_store_active",
        "provider_team_members",
        ["store_id", "is_active"],
    )

    op.add_column(
        "bookings",
        sa.Column("assigned_member_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_bookings_assigned_member_id",
        "bookings",
        "provider_team_members",
        ["assigned_member_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_bookings_assigned_member_id", "bookings", ["assigned_member_id"])


def downgrade() -> None:
    op.drop_index("ix_bookings_assigned_member_id", table_name="bookings")
    op.drop_constraint("fk_bookings_assigned_member_id", "bookings", type_="foreignkey")
    op.drop_column("bookings", "assigned_member_id")
    op.drop_index("ix_provider_team_members_store_active", table_name="provider_team_members")
    op.drop_index("ix_provider_team_members_store_id", table_name="provider_team_members")
    op.drop_table("provider_team_members")
