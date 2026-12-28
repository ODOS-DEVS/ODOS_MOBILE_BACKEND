"""Record a service-provider application, and why one was turned down.

A shop that applied to ODOS as a product seller answered nothing about
services: not the trades it works in, not its coverage, not its credentials.
Those questions live on `vendor_applications` and are asked once, at intake.
A vendor who later decides to offer services has no way to answer them, and
switching services on marked the store `pending` with no application behind
it -- an empty row in a review queue, which an administrator can only guess
at.

Three columns close that gap. `provider_category_ids` holds the trades the
provider says they work in, which `stores` could not record at all even
though `vendor_applications.service_category_ids` has always collected it.
`provider_rejection_reason` lets a refusal say what was wrong, matching
`vendor_applications.rejection_reason` rather than inventing a second
vocabulary for the same idea. `provider_applied_at` is when they asked, so a
queue can be worked oldest-first and a vendor can be told how long they have
been waiting.

Nothing is backfilled. A store that was switched on before this exists keeps
`pending` with no application attached, which is honest: nobody asked it
these questions. The application screen treats a pending store with no
`provider_applied_at` as not yet applied, so those vendors are invited to
fill it in rather than left waiting on a review that has nothing to read.

Revision ID: a7b8c9provider_application
Revises: f6a7b8merge_homepage_services
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a7b8c9provider_application"
down_revision = "f6a7b8merge_homepage_services"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "stores",
        sa.Column(
            "provider_category_ids",
            postgresql.ARRAY(sa.String(length=100)),
            nullable=True,
        ),
    )
    op.add_column(
        "stores",
        sa.Column("provider_rejection_reason", sa.String(length=500), nullable=True),
    )
    op.add_column(
        "stores",
        sa.Column("provider_applied_at", sa.DateTime(timezone=True), nullable=True),
    )

    # The queue reads "everyone waiting, oldest first". Partial, because
    # pending is a small minority of a table that is mostly product shops and
    # will stay that way.
    op.create_index(
        "ix_stores_provider_pending",
        "stores",
        ["provider_applied_at"],
        unique=False,
        postgresql_where=sa.text("provider_verification = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_stores_provider_pending", table_name="stores")
    op.drop_column("stores", "provider_applied_at")
    op.drop_column("stores", "provider_rejection_reason")
    op.drop_column("stores", "provider_category_ids")
