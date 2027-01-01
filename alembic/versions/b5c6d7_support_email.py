"""Email to ODOS support, read and answered in the admin.

Revision ID: b5c6d7supportemail
Revises: a4b5c6wholeaddress
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "b5c6d7supportemail"
down_revision = "a4b5c6wholeaddress"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
WHEN = sa.DateTime(timezone=True)


def _user(column: str) -> sa.Column:
    return sa.Column(column, UUID, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


def upgrade() -> None:
    op.create_table(
        "support_email_threads",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("subject", sa.String(300), nullable=False, server_default=""),
        sa.Column("customer_email", sa.String(320), nullable=False),
        sa.Column("customer_name", sa.String(200), nullable=True),
        _user("customer_user_id"),
        sa.Column("status", sa.String(24), nullable=False, server_default="waiting_on_admin"),
        sa.Column("set_aside", sa.String(12), nullable=True),
        _user("assigned_admin_user_id"),
        sa.Column("assigned_admin_at", WHEN, nullable=True),
        sa.Column("waiting_since", WHEN, nullable=True),
        sa.Column("resolved_at", WHEN, nullable=True),
        sa.Column("unread_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("message_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_message_text", sa.String(300), nullable=False, server_default=""),
        sa.Column("last_message_at", WHEN, nullable=False),
        sa.Column("created_at", WHEN, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "status IN ('waiting_on_admin', 'waiting_on_customer', 'resolved')", name="ck_support_email_threads_status"
        ),
        sa.CheckConstraint("set_aside IN ('spam', 'automatic')", name="ck_support_email_threads_set_aside"),
    )
    op.create_index("ix_support_email_threads_customer_email", "support_email_threads", ["customer_email"])
    op.create_index("ix_support_email_threads_customer_user_id", "support_email_threads", ["customer_user_id"])
    op.create_index(
        "ix_support_email_threads_assigned_admin_user_id", "support_email_threads", ["assigned_admin_user_id"]
    )
    op.create_index(
        "ix_support_email_threads_queue", "support_email_threads", ["set_aside", "status", "last_message_at"]
    )

    op.create_table(
        "support_email_messages",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "thread_id", UUID, sa.ForeignKey("support_email_threads.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("direction", sa.String(3), nullable=False),
        sa.Column("message_id", sa.String(998), nullable=False, unique=True),
        sa.Column("reference_ids", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("from_name", sa.String(200), nullable=True),
        sa.Column("from_email", sa.String(320), nullable=False),
        sa.Column("reply_to", sa.String(320), nullable=True),
        sa.Column("copied_to", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("body", sa.Text(), nullable=False, server_default=""),
        sa.Column("quoted", sa.Text(), nullable=False, server_default=""),
        sa.Column("sender_confirmed", sa.Boolean(), nullable=True),
        sa.Column("in_spam", sa.Boolean(), nullable=False, server_default=sa.false()),
        _user("author_user_id"),
        sa.Column("delivery", sa.String(12), nullable=True),
        sa.Column("delivery_problem", sa.String(300), nullable=True),
        sa.Column("client_key", sa.String(64), nullable=True, unique=True),
        sa.Column("answered_after_seconds", sa.Integer(), nullable=True),
        sa.Column("sent_at", WHEN, nullable=False),
        sa.Column("created_at", WHEN, nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("direction IN ('in', 'out')", name="ck_support_email_messages_direction"),
    )
    op.create_index("ix_support_email_messages_thread_id", "support_email_messages", ["thread_id"])
    op.create_index("ix_support_email_messages_author_user_id", "support_email_messages", ["author_user_id"])
    op.create_index("ix_support_email_messages_sent_at", "support_email_messages", ["sent_at"])

    op.create_table(
        "support_email_attachments",
        sa.Column("id", UUID, primary_key=True),
        sa.Column(
            "message_id", UUID, sa.ForeignKey("support_email_messages.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("position", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("filename", sa.String(200), nullable=False),
        sa.Column("content_type", sa.String(120), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("storage_key", sa.String(500), nullable=True),
    )
    op.create_index("ix_support_email_attachments_message_id", "support_email_attachments", ["message_id"])

    op.create_table(
        "support_mailbox_folders",
        sa.Column("name", sa.String(12), primary_key=True),
        sa.Column("uid_validity", sa.BigInteger(), nullable=True),
        sa.Column("last_uid", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("stuck_uid", sa.BigInteger(), nullable=True),
        sa.Column("stuck_tries", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("checked_at", WHEN, nullable=True),
        sa.Column("problem", sa.String(300), nullable=True),
        sa.Column("problem_since", WHEN, nullable=True),
    )


def downgrade() -> None:
    op.drop_table("support_mailbox_folders")
    op.drop_table("support_email_attachments")
    op.drop_table("support_email_messages")
    op.drop_table("support_email_threads")
