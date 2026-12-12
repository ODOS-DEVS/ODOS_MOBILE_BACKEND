"""Record why a vendor was suspended.

Suspending a vendor closed their stores and changed their status and recorded
nothing about why. So a suspended vendor could never be told, and no copy
change could fix that -- there was nothing to show them.

Nullable, and nothing is made mandatory. A suspension for fraud has to be
instant; a required field would stand between an admin and stopping it. The
column exists so a reason can be given, not so one must be.

Revision ID: b2c3d4suspension_reason
Revises: a1b2c3store_verification
"""

from alembic import op
import sqlalchemy as sa

revision = "b2c3d4suspension_reason"
down_revision = "a1b2c3store_verification"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("vendor_suspension_reason", sa.String(length=500), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "vendor_suspension_reason")
