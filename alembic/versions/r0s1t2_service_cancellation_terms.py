"""Structured cancellation terms on services (D23).

Revision ID: r0s1t2cancellationterms
Revises: q9r0s1walletidempotency

cancellation_policy is free text a provider writes, so the refund could not
follow it. These two columns are the terms the refund follows: free to
cancel up to N hours before the start; after that the provider keeps P% of
the payment. Both null (every existing service) means no policy, so a
cancelled paid booking is refunded in full, as before.
"""

import sqlalchemy as sa
from alembic import op

revision = "r0s1t2cancellationterms"
down_revision = "q9r0s1walletidempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("services", sa.Column("cancellation_free_hours", sa.Integer(), nullable=True))
    op.add_column("services", sa.Column("cancellation_fee_percent", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_services_cancellation_terms", "services",
        "(cancellation_free_hours IS NULL OR cancellation_free_hours BETWEEN 0 AND 720) AND "
        "(cancellation_fee_percent IS NULL OR cancellation_fee_percent BETWEEN 0 AND 100)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_services_cancellation_terms", "services", type_="check")
    op.drop_column("services", "cancellation_fee_percent")
    op.drop_column("services", "cancellation_free_hours")
