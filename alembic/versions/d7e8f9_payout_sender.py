"""Who pays withdrawals by hand, and what each payment was sent with.

Revision ID: d7e8f9payoutsender
Revises: c6d7e8savedreplies
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "d7e8f9payoutsender"
down_revision = "c6d7e8savedreplies"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payout_settings",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column(
            "payer_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("number_ending", sa.String(4), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.add_column("vendor_withdrawal_requests", sa.Column("payout_reference", sa.String(120), nullable=True))
    op.add_column("vendor_withdrawal_requests", sa.Column("paid_from_ending", sa.String(4), nullable=True))
    op.add_column("courier_withdrawal_requests", sa.Column("paid_from_ending", sa.String(4), nullable=True))


def downgrade() -> None:
    op.drop_column("courier_withdrawal_requests", "paid_from_ending")
    op.drop_column("vendor_withdrawal_requests", "paid_from_ending")
    op.drop_column("vendor_withdrawal_requests", "payout_reference")
    op.drop_table("payout_settings")
