"""Reserve inventory at checkout; record what each order holds.

Until now an order took nothing when it was placed: stock, flash-sale units
and voucher uses were re-checked only after the gateway had taken the money,
while cancellation and the unpaid-order sweep "restocked" quantities that had
never been taken (BIZ-001/003/004/009).

`orders.inventory_state` says what this order is holding, so releasing is
exact and happens once:

  * NULL       -- placed before this migration. Stock was taken only if the
                  order was paid (the old activation path); release follows
                  that rule.
  * reserved   -- stock and flash units were taken when the order was placed.
  * released   -- given back (cancelled, expired, payment failed).

`flash_sale_event_products.max_per_user` carries the vendor's per-shopper
limit from the nomination onto the live allocation, where checkout can
enforce it (BIZ-009).

Both columns are nullable and additive; no data is rewritten.

Revision ID: g9h0i1reservation
Revises: f8g9h0adminroles
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "g9h0i1reservation"
down_revision = "f8g9h0adminroles"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("inventory_state", sa.String(length=16), nullable=True))
    op.add_column(
        "flash_sale_event_products",
        sa.Column("max_per_user", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("flash_sale_event_products", "max_per_user")
    op.drop_column("orders", "inventory_state")
