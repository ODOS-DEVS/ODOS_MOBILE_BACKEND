"""Delivery stage 2: handover codes, proof, rider settlement and payouts, rider
document keys.

Revision ID: a1b2c3deliverystage2
Revises: z8a9b0deliverystage1

Additive, and every new NOT NULL column carries a server default:

* deliveries               pickup code (encrypted), its wrong-attempt counter
                           and lock, pickup/drop-off verified-at stamps, the
                           drop-off photo's private storage key
* delivery_attempts        the drop-off code (encrypted) per attempt, its
                           counter, lock and verified-at; CHECK on outcome and
                           at most one in-progress attempt per delivery
* courier_wallet_transactions
                           delivery_id, and the settlement guard re-keyed on it:
                           one order can be carried by more than one delivery
                           over its life (a failed run re-created later), so
                           "one credit per courier per order" was the wrong key.
                           The order-keyed index stays for rows without a
                           delivery, so nothing that relied on it loses it.
* courier_withdrawal_requests
                           paid_at, payout_reference (what an admin records when
                           they mark a manual MoMo payout paid), CHECKs on
                           status and amount
* courier_applications     private storage keys for the five rider documents

Codes are never stored in plaintext: they are Fernet tokens keyed from the
app secret (app/services/delivery_codes.py), so a database read on its own
does not hand anyone a working code.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a1b2c3deliverystage2"
down_revision = "z8a9b0deliverystage1"
branch_labels = None
depends_on = None

_DOCUMENT_KINDS = ("id_front", "id_back", "licence", "vehicle", "selfie")


def upgrade() -> None:
    # --- deliveries ----------------------------------------------------------
    op.add_column("deliveries", sa.Column("pickup_code_cipher", sa.String(255), nullable=True))
    op.add_column(
        "deliveries",
        sa.Column(
            "pickup_code_failed_attempts", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "deliveries", sa.Column("pickup_code_locked_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "deliveries", sa.Column("pickup_verified_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "deliveries", sa.Column("dropoff_verified_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("deliveries", sa.Column("dropoff_photo_key", sa.String(300), nullable=True))
    op.add_column(
        "deliveries", sa.Column("dropoff_photo_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        "ck_deliveries_pickup_code_failed_attempts",
        "deliveries",
        "pickup_code_failed_attempts >= 0",
    )

    # --- delivery_attempts ---------------------------------------------------
    op.add_column(
        "delivery_attempts", sa.Column("dropoff_code_cipher", sa.String(255), nullable=True)
    )
    op.add_column(
        "delivery_attempts",
        sa.Column("code_failed_attempts", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "delivery_attempts",
        sa.Column("code_locked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "delivery_attempts", sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_check_constraint(
        "ck_delivery_attempts_code_failed_attempts",
        "delivery_attempts",
        "code_failed_attempts >= 0",
    )
    op.create_check_constraint(
        "ck_delivery_attempts_outcome",
        "delivery_attempts",
        "outcome IN ('in_progress', 'succeeded', 'failed')",
    )
    op.create_index(
        "uq_delivery_attempts_one_in_progress",
        "delivery_attempts",
        ["delivery_id"],
        unique=True,
        postgresql_where=sa.text("outcome = 'in_progress'"),
    )

    # --- courier_wallet_transactions -----------------------------------------
    op.add_column(
        "courier_wallet_transactions",
        sa.Column(
            "delivery_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("deliveries.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_courier_wallet_transactions_delivery_id",
        "courier_wallet_transactions",
        ["delivery_id"],
    )
    op.drop_index(
        "uq_courier_wallet_tx_courier_order_kind", table_name="courier_wallet_transactions"
    )
    op.create_index(
        "uq_courier_wallet_tx_courier_order_kind",
        "courier_wallet_transactions",
        ["courier_id", "order_id", "kind"],
        unique=True,
        postgresql_where=sa.text("order_id IS NOT NULL AND delivery_id IS NULL"),
    )
    op.create_index(
        "uq_courier_wallet_tx_courier_delivery_kind",
        "courier_wallet_transactions",
        ["courier_id", "delivery_id", "kind"],
        unique=True,
        postgresql_where=sa.text("delivery_id IS NOT NULL"),
    )

    # --- courier_withdrawal_requests -----------------------------------------
    op.add_column(
        "courier_withdrawal_requests",
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "courier_withdrawal_requests",
        sa.Column("payout_reference", sa.String(120), nullable=True),
    )
    op.create_check_constraint(
        "ck_courier_withdrawal_requests_status",
        "courier_withdrawal_requests",
        "status IN ('pending', 'approved', 'processing', 'rejected', 'paid', 'failed')",
    )
    op.create_check_constraint(
        "ck_courier_withdrawal_requests_amount",
        "courier_withdrawal_requests",
        "amount > 0",
    )

    # --- courier_applications ------------------------------------------------
    for kind in _DOCUMENT_KINDS:
        op.add_column(
            "courier_applications",
            sa.Column(f"{kind}_document_key", sa.String(300), nullable=True),
        )


def downgrade() -> None:
    for kind in reversed(_DOCUMENT_KINDS):
        op.drop_column("courier_applications", f"{kind}_document_key")

    op.drop_constraint(
        "ck_courier_withdrawal_requests_amount", "courier_withdrawal_requests", type_="check"
    )
    op.drop_constraint(
        "ck_courier_withdrawal_requests_status", "courier_withdrawal_requests", type_="check"
    )
    op.drop_column("courier_withdrawal_requests", "payout_reference")
    op.drop_column("courier_withdrawal_requests", "paid_at")

    op.drop_index(
        "uq_courier_wallet_tx_courier_delivery_kind", table_name="courier_wallet_transactions"
    )
    op.drop_index(
        "uq_courier_wallet_tx_courier_order_kind", table_name="courier_wallet_transactions"
    )
    # Back to the order-keyed guard. Would fail if a courier was credited for two
    # deliveries of the same order -- which is exactly the case it cannot express.
    op.create_index(
        "uq_courier_wallet_tx_courier_order_kind",
        "courier_wallet_transactions",
        ["courier_id", "order_id", "kind"],
        unique=True,
        postgresql_where=sa.text("order_id IS NOT NULL"),
    )
    op.drop_index(
        "ix_courier_wallet_transactions_delivery_id", table_name="courier_wallet_transactions"
    )
    op.drop_column("courier_wallet_transactions", "delivery_id")

    op.drop_index("uq_delivery_attempts_one_in_progress", table_name="delivery_attempts")
    op.drop_constraint("ck_delivery_attempts_outcome", "delivery_attempts", type_="check")
    op.drop_constraint(
        "ck_delivery_attempts_code_failed_attempts", "delivery_attempts", type_="check"
    )
    op.drop_column("delivery_attempts", "verified_at")
    op.drop_column("delivery_attempts", "code_locked_at")
    op.drop_column("delivery_attempts", "code_failed_attempts")
    op.drop_column("delivery_attempts", "dropoff_code_cipher")

    op.drop_constraint("ck_deliveries_pickup_code_failed_attempts", "deliveries", type_="check")
    op.drop_column("deliveries", "dropoff_photo_at")
    op.drop_column("deliveries", "dropoff_photo_key")
    op.drop_column("deliveries", "dropoff_verified_at")
    op.drop_column("deliveries", "pickup_verified_at")
    op.drop_column("deliveries", "pickup_code_locked_at")
    op.drop_column("deliveries", "pickup_code_failed_attempts")
    op.drop_column("deliveries", "pickup_code_cipher")
