"""Provider projects: past work with its story and before/after photographs.

Revision ID: w5x6y7providerprojects
Revises: v4w5x6emailoutbox

Two new tables. Nothing existing is altered or backfilled.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "w5x6y7providerprojects"
down_revision = "v4w5x6emailoutbox"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "provider_projects",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("store_id", sa.String(50), sa.ForeignKey("stores.id", ondelete="CASCADE"), nullable=False),
        sa.Column("service_id", sa.String(100), sa.ForeignKey("services.id", ondelete="SET NULL"), nullable=True),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("summary", sa.String(300), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("location", sa.String(160), nullable=True),
        sa.Column("completed_on", sa.Date(), nullable=True),
        sa.Column("duration_label", sa.String(80), nullable=True),
        sa.Column("tags", postgresql.ARRAY(sa.String(40)), nullable=True),
        sa.Column("is_published", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_provider_projects_store_id", "provider_projects", ["store_id"])
    op.create_index("ix_provider_projects_service_id", "provider_projects", ["service_id"])
    op.create_index(
        "ix_provider_projects_store_published", "provider_projects", ["store_id", "is_published"]
    )
    op.create_table(
        "provider_project_images",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("provider_projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("image_url", sa.String(600), nullable=False),
        sa.Column("caption", sa.String(255), nullable=True),
        sa.Column("kind", sa.String(10), nullable=False, server_default="gallery"),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "kind IN ('gallery', 'before', 'after')", name="ck_provider_project_images_kind"
        ),
    )
    op.create_index("ix_provider_project_images_project_id", "provider_project_images", ["project_id"])


def downgrade() -> None:
    op.drop_table("provider_project_images")
    op.drop_table("provider_projects")
