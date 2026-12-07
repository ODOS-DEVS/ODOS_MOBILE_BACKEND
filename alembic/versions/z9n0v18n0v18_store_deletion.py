"""Record when a shop was deleted.

Suspension already existed as a status. Deletion needs a date as well as a
state, because an admin may undo it for a grace period and nothing could say
when the clock started.

The row is never removed. Orders, payouts and reviews point at it, and a
shopper reading last month's receipt should still see who they bought from —
marked as a shop that has since closed, rather than a blank where a name was.

Nullable, so every existing shop reads exactly as before.

Revision ID: z9n0v18n0v18
Revises: y8m9u07m9u07
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "z9n0v18n0v18"
down_revision = "y8m9u07m9u07"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "stores",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    # Deleted shops are filtered out of every shopper surface, so the lookup is
    # on the hot path for the catalogue.
    op.create_index("ix_stores_deleted_at", "stores", ["deleted_at"])


def downgrade() -> None:
    op.drop_index("ix_stores_deleted_at", table_name="stores")
    op.drop_column("stores", "deleted_at")
