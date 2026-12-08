"""Store verification: a badge that means something

A shop could say anything about itself and shoppers had no way to tell which
ones ODOS had actually checked. `provider_verification` existed but is about the
person behind a *service* -- a plumber's credentials -- and says nothing about
whether a product shop is a registered business.

Three columns. The status is the badge. `verified_at` is when it was granted, so
it can be shown and audited. The certificate is the evidence an admin looked at,
held as a storage key rather than a URL because a business certificate is not
something to leave on a publicly reachable address.

Revision ID: a1b2c3store_verification
Revises: z9n0v18n0v18
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a1b2c3store_verification"
down_revision = "z9n0v18n0v18"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "stores",
        sa.Column(
            "verification_status",
            sa.String(20),
            nullable=False,
            server_default="unverified",
        ),
    )
    op.add_column(
        "stores",
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
    )
    # The storage key, not a URL. Serving it is an authorised, audited read
    # rather than anyone who has ever seen the link.
    op.add_column(
        "stores",
        sa.Column("business_certificate_key", sa.String(500), nullable=True),
    )
    op.add_column(
        "vendor_applications",
        sa.Column("business_certificate_key", sa.String(500), nullable=True),
    )
    # Shoppers filter and sort on this; admins work a queue of "pending".
    op.create_index(
        "ix_stores_verification_status", "stores", ["verification_status"]
    )

    # Every shop trading today was approved by hand before this column existed,
    # and the limits that come with "unverified" include withholding payouts.
    # Letting the default apply to them would stop seven live businesses from
    # withdrawing money they have already earned, for paperwork that was never
    # asked of them. They are marked verified on the strength of the review they
    # already passed; the certificate requirement starts with new applicants.
    #
    # Scoped to shops that exist at this moment. Anything created afterwards
    # takes the server default and has to earn the badge.
    op.execute(
        """
        UPDATE stores
           SET verification_status = 'verified',
               verified_at = NOW()
         WHERE status = 'active'
           AND deleted_at IS NULL
        """
    )


def downgrade() -> None:
    op.drop_index("ix_stores_verification_status", table_name="stores")
    op.drop_column("vendor_applications", "business_certificate_key")
    op.drop_column("stores", "business_certificate_key")
    op.drop_column("stores", "verified_at")
    op.drop_column("stores", "verification_status")
