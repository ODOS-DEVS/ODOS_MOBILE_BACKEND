"""Record why a store was suspended (BIZ-017).

Reinstating a vendor reopened every one of their stores with status
`suspended`, including a store an admin had suspended on its own account
for an unrelated reason. `stores.suspension_cause` says which act closed it:

  * vendor_suspension -- closed because the vendor was suspended; reopened
                         when the vendor is reinstated.
  * admin             -- suspended directly by an admin; stays closed until an
                         admin reopens it.
  * NULL              -- not suspended.

Backfill: a suspended store whose owner is a suspended vendor is
`vendor_suspension`; any other suspended store is `admin`.

Revision ID: i1j2k3suspensioncause
Revises: h0i1j2statuskind
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "i1j2k3suspensioncause"
down_revision = "h0i1j2statuskind"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stores", sa.Column("suspension_cause", sa.String(length=30), nullable=True))
    op.execute(
        """
        UPDATE stores AS s
           SET suspension_cause = CASE
                 WHEN lower(u.vendor_status::text) = 'suspended' THEN 'vendor_suspension'
                 ELSE 'admin'
               END
          FROM users AS u
         WHERE s.status = 'suspended'
           AND u.id = s.vendor_user_id
        """
    )
    op.execute(
        "UPDATE stores SET suspension_cause = 'admin' "
        "WHERE status = 'suspended' AND suspension_cause IS NULL"
    )


def downgrade() -> None:
    op.drop_column("stores", "suspension_cause")
