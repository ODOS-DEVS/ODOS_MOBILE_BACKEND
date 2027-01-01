"""Tell a campaign ODOS made from one a shop made.

Revision ID: e1f2a3odoscampaigns
Revises: d0e1f2vouchers

A draft of ours that features a single shop looked exactly like that shop's own,
so the shop could rewrite it. Campaigns from before this stay as they were.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "e1f2a3odoscampaigns"
down_revision = "d0e1f2vouchers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "merchandising_campaigns",
        sa.Column("made_by_odos", sa.Boolean(), nullable=False, server_default="false"),
    )


def downgrade() -> None:
    op.drop_column("merchandising_campaigns", "made_by_odos")
