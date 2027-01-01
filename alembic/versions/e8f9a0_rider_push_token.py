"""ODOS Rider gets its own push address, and busy lookups get their indexes.

Revision ID: e8f9a0riderpush
Revises: d7e8f9payoutsender
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "e8f9a0riderpush"
down_revision = "d7e8f9payoutsender"
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_notification_events_kind_target", "notification_events", ["kind", "route_target_id"]),
    ("ix_notification_events_user_created", "notification_events", ["user_id", "created_at"]),
    ("ix_chat_messages_thread_created", "chat_messages", ["thread_id", "created_at"]),
)


def upgrade() -> None:
    op.add_column("users", sa.Column("rider_push_token", sa.String(255), nullable=True))
    op.add_column("users", sa.Column("rider_push_session_key", sa.String(64), nullable=True))
    for name, table, columns in INDEXES:
        op.create_index(name, table, columns, if_not_exists=True)


def downgrade() -> None:
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
    op.drop_column("users", "rider_push_session_key")
    op.drop_column("users", "rider_push_token")
