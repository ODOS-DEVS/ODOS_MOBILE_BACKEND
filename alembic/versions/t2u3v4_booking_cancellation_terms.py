"""Cancellation terms are fixed on the booking (D25, BIZ-046).

Revision ID: t2u3v4bookingterms
Revises: s1t2u3ledgerorderrefund

The refund read the service's live terms at cancel time, so a provider
could set 720 h / 100 % after a booking was paid and keep all of it. The
terms are now copied onto the booking when it is made. Existing bookings
get none, so they keep the full refund they were sold with.
"""

import sqlalchemy as sa
from alembic import op

revision = "t2u3v4bookingterms"
down_revision = "s1t2u3ledgerorderrefund"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bookings", sa.Column("cancellation_free_hours", sa.Integer(), nullable=True))
    op.add_column("bookings", sa.Column("cancellation_fee_percent", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("bookings", "cancellation_fee_percent")
    op.drop_column("bookings", "cancellation_free_hours")
