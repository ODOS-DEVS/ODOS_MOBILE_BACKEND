"""Signing out on the server, and who pays for a delivery the shopper doesn't.

Revision ID: d4e5f6endedsessions
Revises: c3d4e5findingriders

Additive only.

* ended_sessions          one row per sign-in ended before its token expired.
* users                   push_session_key, the sign-in that registered the
                          phone's push token, so ending it stops the pushes too.
* order_packages          shop_delivery_share, what the shop pays towards an
                          ODOS delivery it chose to give away or discount. Zero
                          on every order placed before this.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "d4e5f6endedsessions"
down_revision = "c3d4e5findingriders"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ended_sessions",
        sa.Column("session_key", sa.String(64), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_ended_sessions_user_id", "ended_sessions", ["user_id"])
    op.create_index("ix_ended_sessions_expires_at", "ended_sessions", ["expires_at"])
    op.add_column("users", sa.Column("push_session_key", sa.String(64), nullable=True))
    op.add_column(
        "order_packages",
        sa.Column("shop_delivery_share", sa.Float(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("order_packages", "shop_delivery_share")
    op.drop_column("users", "push_session_key")
    op.drop_table("ended_sessions")
