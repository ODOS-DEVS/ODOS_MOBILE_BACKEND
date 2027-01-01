"""An order line remembers the agreed price it was sold at.

Revision ID: c9d0e1agreedline
Revises: b8c9d0markets

A payment that fails gives the agreed price back to the shopper, which wipes the
order from the agreement. If that payment then goes through after all, the order
has to be able to say which agreement it was priced with.

One order may also hold several agreed prices. The unique index on the order
refused that, so a cart with two of them could not be paid for.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c9d0e1agreedline"
down_revision = "b8c9d0markets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("order_items", sa.Column("negotiated_agreement_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.drop_index("uq_agreement_single_order", table_name="negotiation_agreements")
    op.create_index("ix_negotiation_agreements_order_id", "negotiation_agreements", ["order_id"])


def downgrade() -> None:
    op.drop_index("ix_negotiation_agreements_order_id", table_name="negotiation_agreements")
    op.create_index(
        "uq_agreement_single_order",
        "negotiation_agreements",
        ["order_id"],
        unique=True,
        postgresql_where=sa.text("order_id IS NOT NULL"),
    )
    op.drop_column("order_items", "negotiated_agreement_id")
