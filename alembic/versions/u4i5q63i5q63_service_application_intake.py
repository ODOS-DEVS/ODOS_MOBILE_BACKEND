"""Ask a service business the questions a service business can answer.

`vendor_applications` asked everyone for a product category, a market stall
and a photograph of their shop. A mobile plumber has none of those, so the
only way through the form was to invent answers -- and the verification team
then reviewed fiction.

These columns are the service half of the intake: which of the real
`service_categories` the provider works in, where they will travel, how the
work happens, how long they have done it, what they are certified in, whether
customers can visit at all, and photographs of finished work in place of a
shop front.

The matching `provider_*` columns on `stores` are where approval copies them,
so the answers survive past the review queue and can carry a public provider
profile. `stores` already had `provider_credentials` and
`provider_years_experience`; this adds the three that were missing.

Everything is nullable. A product-only application answers none of it, which
is every application that existed before this, and a shop is never asked.

Revision ID: u4i5q63i5q63
Revises: t3h4p52h4p52
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "u4i5q63i5q63"
down_revision = "t3h4p52h4p52"
branch_labels = None
depends_on = None

APPLICATION_COLUMNS = [
    ("service_category_ids", postgresql.ARRAY(sa.String(length=60))),
    ("service_areas", postgresql.ARRAY(sa.String(length=120))),
    ("service_location_modes", postgresql.ARRAY(sa.String(length=20))),
    ("years_experience", sa.Integer()),
    ("qualifications", postgresql.ARRAY(sa.String(length=200))),
    ("has_physical_premises", sa.Boolean()),
    ("portfolio_image_urls", postgresql.ARRAY(sa.String(length=500))),
]

STORE_COLUMNS = [
    ("provider_service_areas", postgresql.ARRAY(sa.String(length=120))),
    ("provider_location_modes", postgresql.ARRAY(sa.String(length=20))),
    ("provider_portfolio_urls", postgresql.ARRAY(sa.String(length=500))),
]


def upgrade() -> None:
    for name, kind in APPLICATION_COLUMNS:
        op.add_column("vendor_applications", sa.Column(name, kind, nullable=True))
    for name, kind in STORE_COLUMNS:
        op.add_column("stores", sa.Column(name, kind, nullable=True))

    # The review queue is filtered by trade, so make that lookup cheap. The
    # other arrays are only ever read one application at a time.
    op.create_index(
        "ix_vendor_applications_service_category_ids",
        "vendor_applications",
        ["service_category_ids"],
        postgresql_using="gin",
    )


def downgrade() -> None:
    op.drop_index(
        "ix_vendor_applications_service_category_ids",
        table_name="vendor_applications",
    )
    for name, _ in STORE_COLUMNS:
        op.drop_column("stores", name)
    for name, _ in APPLICATION_COLUMNS:
        op.drop_column("vendor_applications", name)
