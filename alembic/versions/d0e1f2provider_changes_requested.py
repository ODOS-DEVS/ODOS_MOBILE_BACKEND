"""Let a reviewer ask for one more thing instead of refusing.

A service-provider application could only be approved or turned down. Every
real review queue needs a third answer, because most incomplete applications
are not bad ones -- the certificate is a photograph of a photograph, the
portfolio is three stock images, the coverage area says "everywhere". Refusing
those is both wrong and expensive: the vendor reads `unverified` with a
complaint attached, and either argues or gives up.

`changes_requested` keeps the application open and names what is missing.
`provider_changes_requested` holds the request itself, deliberately separate
from `provider_rejection_reason` -- a refusal and a question are different
things to receive, and one column holding both would make "send a clearer
certificate" arrive as a rejection.

`provider_reviewed_at` is when a reviewer last touched it, which is what turns
the queue from "oldest application" into "oldest application nobody has
answered".

Nothing is backfilled and no existing value changes meaning. A store sitting
at `pending` or `unverified` today stays exactly where it is.

The pending index is widened to cover both states the queue works from, so
"waiting on us" and "waiting on them" are each one index scan rather than a
sequential one over a table that is overwhelmingly product shops.

Revision ID: d0e1f2provider_changes_requested
Revises: c9d0e1quotation_offers
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "d0e1f2provider_changes_requested"
down_revision = "c9d0e1quotation_offers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "stores",
        sa.Column("provider_changes_requested", sa.String(length=1000), nullable=True),
    )
    op.add_column(
        "stores",
        sa.Column("provider_reviewed_at", sa.DateTime(timezone=True), nullable=True),
    )

    # Replace the pending-only index with one covering both open states.
    op.drop_index("ix_stores_provider_pending", table_name="stores")
    op.create_index(
        "ix_stores_provider_open_application",
        "stores",
        ["provider_verification", "provider_applied_at"],
        unique=False,
        postgresql_where=sa.text(
            "provider_verification IN ('pending', 'changes_requested')"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_stores_provider_open_application", table_name="stores")
    op.create_index(
        "ix_stores_provider_pending",
        "stores",
        ["provider_applied_at"],
        unique=False,
        postgresql_where=sa.text("provider_verification = 'pending'"),
    )

    # A store mid-review when this is rolled back has no column to hold the
    # request any more. Send it back to `pending` rather than leaving it in a
    # state the old code does not understand, which would read as "verified"
    # to nothing and strand the vendor on a screen with no action.
    op.execute(
        "UPDATE stores SET provider_verification = 'pending' "
        "WHERE provider_verification = 'changes_requested'"
    )

    op.drop_column("stores", "provider_reviewed_at")
    op.drop_column("stores", "provider_changes_requested")
