"""One allocation for every discount (decision D11; BIZ-023/024/006/027).

* order_items.discount_allocated / vendor_discount_allocated: the pesewa-exact
  share of the order's discounts each line carries, fixed at order creation.
  Settlement, refunds and reversals read these instead of recomputing.
  NULL on orders placed before this migration (they keep the old, now
  scope-safe, apportionment).
* order_applied_vouchers: every voucher applied to an order, not only the
  primary, so each one's usage is counted while the order is open (BIZ-024).
* voucher_redemptions: one redemption per (order, voucher) instead of per
  order, so a stacked secondary voucher is redeemed too.

Revision ID: m5n6o7allocation
Revises: l4m5n6contactpublic
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "m5n6o7allocation"
down_revision = "l4m5n6contactpublic"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("order_items", sa.Column("discount_allocated", sa.Numeric(12, 2), nullable=True))
    op.add_column("order_items", sa.Column("vendor_discount_allocated", sa.Numeric(12, 2), nullable=True))
    op.create_table(
        "order_applied_vouchers",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("order_id", UUID(as_uuid=True), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("voucher_id", UUID(as_uuid=True), sa.ForeignKey("vouchers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("voucher_code", sa.String(40), nullable=False),
        sa.Column("discount_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("funding", sa.String(20), nullable=False, server_default="vendor"),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("order_id", "voucher_id", name="uq_order_applied_vouchers_order_voucher"),
    )
    op.create_index("ix_order_applied_vouchers_voucher_id", "order_applied_vouchers", ["voucher_id"])
    op.create_index("ix_order_applied_vouchers_order_id", "order_applied_vouchers", ["order_id"])
    op.drop_constraint("voucher_redemptions_order_id_key", "voucher_redemptions", type_="unique")
    op.create_unique_constraint(
        "uq_voucher_redemptions_order_voucher", "voucher_redemptions", ["order_id", "voucher_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_voucher_redemptions_order_voucher", "voucher_redemptions", type_="unique")
    op.create_unique_constraint("voucher_redemptions_order_id_key", "voucher_redemptions", ["order_id"])
    op.drop_index("ix_order_applied_vouchers_order_id", table_name="order_applied_vouchers")
    op.drop_index("ix_order_applied_vouchers_voucher_id", table_name="order_applied_vouchers")
    op.drop_table("order_applied_vouchers")
    op.drop_column("order_items", "vendor_discount_allocated")
    op.drop_column("order_items", "discount_allocated")
