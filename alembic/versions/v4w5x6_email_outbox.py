"""Staging email outbox (STG-7).

Revision ID: v4w5x6emailoutbox
Revises: u3v4w5walletrefundperrefund

A new, independent table. Only staging writes to it; production leaves it empty.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "v4w5x6emailoutbox"
down_revision = "u3v4w5walletrefundperrefund"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_outbox",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("to_email", sa.String(254), nullable=False),
        sa.Column("to_name", sa.String(160), nullable=True),
        sa.Column("subject", sa.String(255), nullable=False),
        sa.Column("code", sa.String(12), nullable=True),
        sa.Column("text_content", sa.Text(), nullable=False, server_default=""),
        sa.Column("html_content", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_email_outbox_to_email", "email_outbox", ["to_email"])
    op.create_index("ix_email_outbox_created_at", "email_outbox", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_email_outbox_created_at", table_name="email_outbox")
    op.drop_index("ix_email_outbox_to_email", table_name="email_outbox")
    op.drop_table("email_outbox")
