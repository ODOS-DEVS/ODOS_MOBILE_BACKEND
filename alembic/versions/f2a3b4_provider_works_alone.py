"""A provider can say they work alone.

Revision ID: f2a3b4worksalone
Revises: e1f2a3odoscampaigns

Times were taken per service, so one person could be booked twice at once.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "f2a3b4worksalone"
down_revision = "e1f2a3odoscampaigns"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "stores", sa.Column("works_alone", sa.Boolean(), nullable=False, server_default=sa.text("false"))
    )


def downgrade() -> None:
    op.drop_column("stores", "works_alone")
