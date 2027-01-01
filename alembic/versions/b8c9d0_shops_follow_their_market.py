"""Shops carry their market's current slug.

Revision ID: b8c9d0markets
Revises: a7b8c9trips

Renaming a market used to leave the old slug on its shops, so they were
missing from the market they belong to. The market id was right all along.
"""

from __future__ import annotations

from alembic import op

revision = "b8c9d0markets"
down_revision = "a7b8c9trips"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE stores SET market_slug = markets.slug FROM markets "
        "WHERE stores.market_id = markets.id AND stores.market_slug IS DISTINCT FROM markets.slug"
    )


def downgrade() -> None:
    """The old slugs matched no market, so there is nothing to put back."""
