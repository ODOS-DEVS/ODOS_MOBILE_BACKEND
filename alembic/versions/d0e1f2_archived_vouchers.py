"""A shop's archived voucher leaves its list for good.

Revision ID: d0e1f2vouchers
Revises: c9d0e1agreedline

Archiving only switched a voucher off, so it came back as "Paused".
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "d0e1f2vouchers"
down_revision = "c9d0e1agreedline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("vouchers", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("vouchers", "archived_at")
