"""Storefront contact details are opt-in (decision D10, UX-023).

Approval copied the applicant's login email and application phone onto the
public store. `stores.contact_public` gates whether the store phone/email are
shown publicly. Backfill: true only for stores whose contact details were
entered by the vendor rather than copied from the owner's login or
application; every store whose phone or email equals one of those stays
hidden until the vendor confirms in store settings. Data is not changed.

Revision ID: l4m5n6contactpublic
Revises: k3l4m5servicetrades
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "l4m5n6contactpublic"
down_revision = "k3l4m5servicetrades"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "stores",
        sa.Column("contact_public", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.execute(
        """
        UPDATE stores AS s
           SET contact_public = true
          FROM users AS u
         WHERE u.id = s.vendor_user_id
           AND (s.phone IS NOT NULL OR s.email IS NOT NULL)
           AND (s.email IS NULL OR lower(s.email) <> lower(coalesce(u.email, '')))
           AND (s.phone IS NULL OR (
                 s.phone <> coalesce(u.phone_number, '')
                 AND NOT EXISTS (
                       SELECT 1 FROM vendor_applications va
                        WHERE va.user_id = u.id
                          AND (va.phone_number = s.phone OR va.whatsapp_number = s.phone)
                     )
               ))
        """
    )


def downgrade() -> None:
    op.drop_column("stores", "contact_public")
