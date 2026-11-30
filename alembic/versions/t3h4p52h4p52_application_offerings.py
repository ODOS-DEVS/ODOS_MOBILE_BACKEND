"""Record which business a vendor is applying to run.

`vendor_applications` was entirely product-shaped: store name, market, shop
photo, business category. There was no way to say "I fix plumbing, I do not
have a shop", so every approval created a store on the `{products}` default
and dropped a service provider into a dashboard built around inventory.

The column mirrors `stores.offerings` exactly -- same name, same type, same
values, same default -- so approval copies it straight across.

Nothing existing changes meaning: the default makes every application already
in the table read as the product business it was, which is what it was.

Revision ID: t3h4p52h4p52
Revises: s2g3o41g3o41
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "t3h4p52h4p52"
down_revision = "s2g3o41g3o41"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "vendor_applications",
        sa.Column(
            "offerings",
            postgresql.ARRAY(sa.String(length=20)),
            nullable=True,
            server_default="{products}",
        ),
    )
    # Backfill explicitly rather than relying on the default alone: the default
    # only applies to rows written from here on, and a NULL would otherwise
    # read as "unknown" where the honest answer is "products".
    op.execute(
        "UPDATE vendor_applications SET offerings = '{products}' WHERE offerings IS NULL"
    )

    # Finding the service applications in the review queue is the whole point
    # of the column, so make that query cheap.
    op.create_index(
        "ix_vendor_applications_offerings",
        "vendor_applications",
        ["offerings"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index("ix_vendor_applications_offerings", table_name="vendor_applications")
    op.drop_column("vendor_applications", "offerings")
