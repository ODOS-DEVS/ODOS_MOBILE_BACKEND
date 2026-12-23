"""One wallet credit per order refund, not per order (BIZ-045 follow-up).

Revision ID: u3v4w5walletrefundperrefund
Revises: t2u3v4bookingterms

uq_customer_wallet_tx_user_order_kind allowed one credit_order_refund per
(shopper, order). A multi-vendor order where two sellers cancel has two
OrderRefunds, so the second refund paid to the wallet hit the constraint and
failed with a 500. credit_order_refund is now deduplicated per refund by its
idempotency key (order_refund:<id>, D22), like credit_return is per return.
"""

from alembic import op

revision = "u3v4w5walletrefundperrefund"
down_revision = "t2u3v4bookingterms"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_customer_wallet_tx_user_order_kind", table_name="customer_wallet_transactions")
    op.execute(
        "CREATE UNIQUE INDEX uq_customer_wallet_tx_user_order_kind ON customer_wallet_transactions "
        "(user_id, order_id, kind) WHERE kind NOT IN ('credit_return', 'credit_order_refund')"
    )


def downgrade() -> None:
    op.drop_index("uq_customer_wallet_tx_user_order_kind", table_name="customer_wallet_transactions")
    op.execute(
        "CREATE UNIQUE INDEX uq_customer_wallet_tx_user_order_kind ON customer_wallet_transactions "
        "(user_id, order_id, kind) WHERE kind <> 'credit_return'"
    )
