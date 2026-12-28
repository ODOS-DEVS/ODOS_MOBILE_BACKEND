"""stores.contact_confirmed_at (decision D19, UX-023 reopen).

Contact values copied from the owner's login at approval, before D10, were
never confirmed by the vendor. A store's phone, email and WhatsApp number are
now public only when contact_public is true *and* the vendor has saved them
through store settings (this timestamp). Nothing is backfilled and no stored
value is deleted.

Revision ID: n6o7p8contactconfirmed
Revises: m5n6o7allocation
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "n6o7p8contactconfirmed"
down_revision = "m5n6o7allocation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stores", sa.Column("contact_confirmed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("stores", "contact_confirmed_at")
