"""Reporting content and blocking people.

Revision ID: e5f6a7reportsblocks
Revises: d4e5f6endedsessions

Additive only.

* user_blocks      one row per person who blocked another.
* content_reports  one row per report, with the content as it read at the time.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "e5f6a7reportsblocks"
down_revision = "d4e5f6endedsessions"
branch_labels = None
depends_on = None


def _user(name: str, *, ondelete: str, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name,
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("users.id", ondelete=ondelete),
        nullable=nullable,
    )


def _store() -> sa.Column:
    return sa.Column(
        "store_id", sa.String(50), sa.ForeignKey("stores.id", ondelete="SET NULL"), nullable=True
    )


def _created() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "user_blocks",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _user("blocker_user_id", ondelete="CASCADE"),
        _user("blocked_user_id", ondelete="CASCADE"),
        sa.Column("known_as", sa.String(20), nullable=False),
        _store(),
        _created(),
        sa.UniqueConstraint("blocker_user_id", "blocked_user_id", name="uq_user_blocks_pair"),
        sa.CheckConstraint("blocker_user_id <> blocked_user_id", name="ck_user_blocks_not_self"),
    )
    op.create_index("ix_user_blocks_blocked_user_id", "user_blocks", ["blocked_user_id"])

    op.create_table(
        "content_reports",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _user("reporter_user_id", ondelete="CASCADE"),
        sa.Column("target_type", sa.String(20), nullable=False),
        sa.Column("target_id", sa.String(100), nullable=False),
        _user("reported_user_id", ondelete="SET NULL", nullable=True),
        _store(),
        sa.Column("reason", sa.String(30), nullable=False),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("snapshot", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(20), server_default="open", nullable=False),
        _user("resolved_by_user_id", ondelete="SET NULL", nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        _created(),
    )
    op.create_index(
        "uq_content_reports_open",
        "content_reports",
        ["reporter_user_id", "target_type", "target_id"],
        unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )
    op.create_index("ix_content_reports_status_created", "content_reports", ["status", "created_at"])
    op.create_index("ix_content_reports_target", "content_reports", ["target_type", "target_id"])
    op.create_index("ix_content_reports_reported_user_id", "content_reports", ["reported_user_id"])


def downgrade() -> None:
    op.drop_table("content_reports")
    op.drop_table("user_blocks")
