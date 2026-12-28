"""A package can require a minimum order.

Caterers price per plate with a floor -- "jollof and chicken, GH₵45 a plate,
minimum fifty" -- and so do printers, event staff and anyone whose job only
makes sense above a certain size. `service_packages` could express the price
and what it included, but not the floor, so a caterer either advertised a
per-plate price they could not honour for four plates, or priced the whole
job and lost the per-plate clarity that makes it comparable.

Defaults to 1, which is what every existing package means today: one of
this, at this price. Nothing changes for a package that never sets it.

Revision ID: b8c9d0package_min_quantity
Revises: a7b8c9provider_application
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "b8c9d0package_min_quantity"
down_revision = "a7b8c9provider_application"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "service_packages",
        sa.Column(
            "min_quantity",
            sa.Integer(),
            nullable=False,
            server_default="1",
        ),
    )
    # A floor below one is not a floor, and the booking maths divides by it.
    op.create_check_constraint(
        "ck_service_packages_min_quantity_positive",
        "service_packages",
        "min_quantity >= 1",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_service_packages_min_quantity_positive",
        "service_packages",
        type_="check",
    )
    op.drop_column("service_packages", "min_quantity")
