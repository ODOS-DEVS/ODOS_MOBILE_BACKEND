"""Order refunds get their own treasury entries (D26, BIZ-045).

Revision ID: s1t2u3ledgerorderrefund
Revises: r0s1t2cancellationterms

An order refund paid to the wallet (or recorded as a manual transfer)
booked nothing in the treasury: the cash left, but the liability,
delivery-fee reserve and commission still showed it as held. Ledger
entries can now point at the order_refund they reverse, one per
(refund, kind).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "s1t2u3ledgerorderrefund"
down_revision = "r0s1t2cancellationterms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "platform_ledger_entries",
        sa.Column("order_refund_id", UUID(as_uuid=True),
                  sa.ForeignKey("order_refunds.id", ondelete="SET NULL"), nullable=True),
    )
    op.create_index("ix_platform_ledger_entries_order_refund_id", "platform_ledger_entries", ["order_refund_id"])
    op.create_index("uq_platform_ledger_order_refund_kind", "platform_ledger_entries",
                    ["order_refund_id", "kind"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_platform_ledger_order_refund_kind", table_name="platform_ledger_entries")
    op.drop_index("ix_platform_ledger_entries_order_refund_id", table_name="platform_ledger_entries")
    op.drop_column("platform_ledger_entries", "order_refund_id")
