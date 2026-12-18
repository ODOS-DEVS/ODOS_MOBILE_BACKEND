"""Let an enquiry say what it can spend, and which tier it started from.

An enquiry carried a brief, a date and a place. Two things it could not carry
are the two a provider asks for first.

`budget_amount` is what the customer has, if they choose to say. It does not
cap the quote and is not enforced anywhere -- a provider who knows the budget
can propose the job that fits it rather than guessing high and losing the
work, or say early that it cannot be done for that, which saves both sides a
week of messages.

`package_id` is the tier the customer was looking at when they asked. "Like
your Standard package but for two rooms" is the most common shape of enquiry
there is, and without this the provider starts from nothing and reconstructs
it from prose.

SET NULL on the package, not CASCADE: a provider retiring a tier must not
delete the enquiries that referenced it, which are the record of what was
being discussed.

Revision ID: b4c5d6enquiry_budget_package
Revises: a3b4c5booking_loop
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "b4c5d6enquiry_budget_package"
down_revision = "a3b4c5booking_loop"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "service_quotations", sa.Column("budget_amount", sa.Float(), nullable=True)
    )
    op.add_column(
        "service_quotations",
        sa.Column("package_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_service_quotations_package",
        "service_quotations",
        "service_packages",
        ["package_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        "ck_quotations_budget",
        "service_quotations",
        "budget_amount IS NULL OR budget_amount >= 0",
    )


def downgrade() -> None:
    op.drop_constraint("ck_quotations_budget", "service_quotations", type_="check")
    op.drop_constraint(
        "fk_service_quotations_package", "service_quotations", type_="foreignkey"
    )
    op.drop_column("service_quotations", "package_id")
    op.drop_column("service_quotations", "budget_amount")
