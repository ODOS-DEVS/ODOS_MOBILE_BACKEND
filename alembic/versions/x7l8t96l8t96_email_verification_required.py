"""Require email verification from new accounts, without locking out old ones.

Nothing has ever enforced `is_verified`: an account could sign up, ignore the
email and shop normally. Enforcing it outright would also lock out everyone
who already did that -- real shoppers, some with order history, who were
never asked.

So the rule applies per account. New rows default to required; every row that
exists when this runs is marked not-required, which freezes the existing
population as grandfathered and makes the exception visible in the data
rather than implied by a date in code.

Revision ID: x7l8t96l8t96
Revises: w6k7s85k7s85
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "x7l8t96l8t96"
down_revision = "w6k7s85k7s85"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "email_verification_required",
            sa.Boolean(),
            nullable=False,
            server_default="true",
        ),
    )
    # Everyone who is already here keeps the access they have. Verified users
    # are unaffected either way; this matters for the unverified ones.
    op.execute("UPDATE users SET email_verification_required = false")


def downgrade() -> None:
    op.drop_column("users", "email_verification_required")
