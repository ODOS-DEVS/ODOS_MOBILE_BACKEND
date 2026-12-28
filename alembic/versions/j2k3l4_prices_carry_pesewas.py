"""Prices carry pesewas (decision D9, UX-013).

Product, flash-sale, campaign opt-in and negotiation prices were INTEGER
whole cedis, so GH₵150.50 could not be stored. They become NUMERIC(12, 2).
Existing values convert exactly (150 -> 150.00); nothing is rewritten.

Revision ID: j2k3l4pesewas
Revises: i1j2k3suspensioncause
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "j2k3l4pesewas"
down_revision = "i1j2k3suspensioncause"
branch_labels = None
depends_on = None

COLUMNS = {
    "products": ("price", "old_price", "regular_price", "min_acceptable_price"),
    "flash_sale_event_products": ("flash_sale_price", "flash_sale_old_price"),
    "flash_sale_nominations": ("proposed_price", "proposed_old_price"),
    "merchandising_campaign_opt_ins": ("proposed_price", "proposed_old_price"),
    "price_negotiations": ("listed_unit_price",),
    "negotiation_offers": ("unit_price",),
    "negotiation_agreements": ("listed_unit_price", "agreed_unit_price"),
}


def upgrade() -> None:
    for table, columns in COLUMNS.items():
        for column in columns:
            op.alter_column(
                table,
                column,
                type_=sa.Numeric(12, 2),
                existing_type=sa.Integer(),
                postgresql_using=f"{column}::numeric(12,2)",
            )


def downgrade() -> None:
    # Rounds any pesewas away; only for rolling back a deploy.
    for table, columns in COLUMNS.items():
        for column in columns:
            op.alter_column(
                table,
                column,
                type_=sa.Integer(),
                existing_type=sa.Numeric(12, 2),
                postgresql_using=f"round({column})::integer",
            )
