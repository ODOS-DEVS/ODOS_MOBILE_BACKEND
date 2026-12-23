"""One wallet entry per money event: idempotency keys on wallet transactions (D22).

Revision ID: q9r0s1walletidempotency
Revises: p8q9r0producthiddenby

BIZ-040/041: parallel requests each credited a wallet because the
"already credited?" check read before anything was locked and nothing in
the database forbade a second row. Every credit tied to a booking or order
now carries an idempotency_key that is unique.

Backfill gives the key to the earliest existing row of each event. Later
duplicates (only Agent 2's QA rows on the local stack) keep a NULL key, so
nothing is deleted or rewritten; scripts/reverse_duplicate_wallet_credits.py
books audited reversals against them.
"""

import sqlalchemy as sa
from alembic import op

revision = "q9r0s1walletidempotency"
down_revision = "p8q9r0producthiddenby"
branch_labels = None
depends_on = None

_CUSTOMER = {
    "credit_booking_refund": "'booking_refund:' || (metadata_json->>'booking_id')",
    "credit_order_refund": "'order_refund:' || (metadata_json->>'order_refund_id')",
    "credit_return": "'return:' || return_request_id::text",
}
_VENDOR = {
    "booking_earning": "'booking_earning:' || booking_id::text",
    "sale_settlement": "'sale_settlement:' || order_id::text || ':' || vendor_user_id::text",
    "refund_reversal": "'refund_reversal:' || return_request_id::text || ':' || vendor_user_id::text",
}


def _backfill(table: str, kinds: dict[str, str]) -> None:
    for kind, expression in kinds.items():
        op.execute(
            f"""
            UPDATE {table} t SET idempotency_key = ranked.key
            FROM (
                SELECT id, {expression} AS key,
                       row_number() OVER (PARTITION BY {expression} ORDER BY created_at, id) AS rn
                FROM {table}
                WHERE kind = '{kind}'
            ) ranked
            WHERE t.id = ranked.id AND ranked.rn = 1 AND ranked.key IS NOT NULL
            """
        )


def upgrade() -> None:
    for table in ("customer_wallet_transactions", "vendor_wallet_transactions"):
        op.add_column(table, sa.Column("idempotency_key", sa.String(length=160), nullable=True))
    _backfill("customer_wallet_transactions", _CUSTOMER)
    _backfill("vendor_wallet_transactions", _VENDOR)
    op.create_index("uq_customer_wallet_txn_idempotency", "customer_wallet_transactions",
                    ["idempotency_key"], unique=True)
    op.create_index("uq_vendor_wallet_txn_idempotency", "vendor_wallet_transactions",
                    ["idempotency_key"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_vendor_wallet_txn_idempotency", table_name="vendor_wallet_transactions")
    op.drop_index("uq_customer_wallet_txn_idempotency", table_name="customer_wallet_transactions")
    for table in ("customer_wallet_transactions", "vendor_wallet_transactions"):
        op.drop_column(table, "idempotency_key")
