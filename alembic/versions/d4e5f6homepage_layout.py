"""The home page's arrangement becomes something an admin can change.

Everything *in* the home page was already administrable -- campaigns, banners,
flash events, categories, markets. The page itself was not: reordering two
sections, or hiding one for a week, meant a developer and a release.

A layout is one row, not a row per section. Administrators publish "the home
page" as a unit, and restoring half an arrangement is never what anyone wants.
It also means a section the storefront gains later needs no migration -- it
simply has no entry, and the storefront falls back to its own default for it.

No row is created here. Absent a published layout the storefront renders the
order it is built with, which is exactly the behaviour on the day before this
shipped; the first publish is what starts overriding it.

Revision ID: d4e5f6homepage_layout
Revises: c3d4e5category_min_price
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "d4e5f6homepage_layout"
down_revision = "c3d4e5category_min_price"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "homepage_layouts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("status", sa.String(length=20), server_default="draft", nullable=False),
        sa.Column("sections", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("note", sa.String(length=200), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "published_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "updated_by_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_homepage_layouts_status", "homepage_layouts", ["status"])
    # Resolving the live layout reads published rows by start time on every
    # cold cache fill of the home page.
    op.create_index(
        "ix_homepage_layouts_status_starts_at", "homepage_layouts", ["status", "starts_at"]
    )
    # One working copy, enforced by the database rather than by convention:
    # two drafts means two administrators silently overwriting each other.
    op.create_index(
        "uq_homepage_layouts_single_draft",
        "homepage_layouts",
        ["status"],
        unique=True,
        postgresql_where=sa.text("status = 'draft'"),
    )


def downgrade() -> None:
    op.drop_index("uq_homepage_layouts_single_draft", table_name="homepage_layouts")
    op.drop_index("ix_homepage_layouts_status_starts_at", table_name="homepage_layouts")
    op.drop_index("ix_homepage_layouts_status", table_name="homepage_layouts")
    op.drop_table("homepage_layouts")
