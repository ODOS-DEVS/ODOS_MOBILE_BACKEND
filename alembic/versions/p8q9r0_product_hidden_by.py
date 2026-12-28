"""Record who hid a product, so a vendor can't re-show what an admin hid.

Revision ID: p8q9r0producthiddenby
Revises: o7p8q9providertrades
"""

import sqlalchemy as sa
from alembic import op

revision = "p8q9r0producthiddenby"
down_revision = "o7p8q9providertrades"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # "vendor" | "admin" | null. Existing hidden rows stay null, read as the
    # vendor's own (their behaviour so far), so no product changes state.
    op.add_column("products", sa.Column("hidden_by", sa.String(length=10), nullable=True))


def downgrade() -> None:
    op.drop_column("products", "hidden_by")
