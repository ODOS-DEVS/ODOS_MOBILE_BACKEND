"""Put restocked products back on sale.

Revision ID: f6a7b8relist
Revises: e5f6a7reportsblocks

Until now adding stock left a sold-out product hidden until the seller also
republished it. Those already restocked are still hidden; this relists them.
A product somebody hid stays hidden.
"""

from __future__ import annotations

from alembic import op

revision = "f6a7b8relist"
down_revision = "e5f6a7reportsblocks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE products SET status = 'active', is_active = true "
        "WHERE status = 'out_of_stock' AND stock > 0 AND hidden_by IS NULL"
    )


def downgrade() -> None:
    """Nothing to undo: which rows were relisted is not recorded."""
