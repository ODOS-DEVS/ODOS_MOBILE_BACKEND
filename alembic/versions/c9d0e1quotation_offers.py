"""Record the back-and-forth, not just the final number.

A service quotation held one price: the provider named it, the customer took
it or left it. That is not how work is bought here. "Three bedrooms needs two
coats and I supply the paint" is answered with "I'll buy the paint myself" --
and the price that ends the conversation is rarely the one that started it.

Products have had this since price negotiation shipped: `negotiation_offers`
records every bid with its author and an explicit `superseded` state, kept
rather than deleted so the history reads as the back-and-forth it actually
was. Services get the same shape and the same vocabulary, because a customer
haggling over a sofa and over a paint job should not meet two different ideas
of what an offer is.

`service_quotations.quoted_amount` stays, and stays meaningful: it mirrors
whichever offer is currently live, so every existing reader -- the accept
path, the booking it creates, the provider's list -- keeps working without
knowing this table exists.

Amounts are `Float` here, matching `service_quotations.quoted_amount` and the
rest of the services money path, rather than the integer pesewas the product
negotiation uses. Mixing the two inside one table is how rounding bugs start.

Revision ID: c9d0e1quotation_offers
Revises: b8c9d0package_min_quantity
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c9d0e1quotation_offers"
down_revision = "b8c9d0package_min_quantity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "service_quotation_offers",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "quotation_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("service_quotations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        #: customer | provider. Which side of the table this came from, kept
        #: separately from the user id so a deleted account still leaves a
        #: readable history.
        sa.Column("actor_role", sa.String(length=20), nullable=False),
        sa.Column("amount", sa.Float(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="GHS"),
        sa.Column("message", sa.Text(), nullable=True),
        #: What the price buys, in the offerer's words. Scope is what the
        #: argument is actually about; a number with no terms attached is the
        #: thing people remember differently afterwards.
        sa.Column("estimated_duration_minutes", sa.Integer(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("responded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("amount >= 0", name="ck_quotation_offers_amount_non_negative"),
        sa.CheckConstraint(
            "actor_role IN ('customer','provider')",
            name="ck_quotation_offers_actor_role",
        ),
        sa.CheckConstraint(
            "status IN ('pending','accepted','rejected','withdrawn','superseded')",
            name="ck_quotation_offers_status",
        ),
    )

    # The thread, read oldest-first, is the only way this table is ever read.
    op.create_index(
        "ix_quotation_offers_thread",
        "service_quotation_offers",
        ["quotation_id", "created_at"],
    )

    # At most one live offer per quotation. Two pending offers means two
    # prices could be accepted, and "accept" would be ambiguous about which.
    # Enforced here rather than in the controller because the superseding
    # happens on every counter and a missed one is a double sale.
    op.create_index(
        "ix_quotation_offers_one_live",
        "service_quotation_offers",
        ["quotation_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_quotation_offers_one_live", table_name="service_quotation_offers")
    op.drop_index("ix_quotation_offers_thread", table_name="service_quotation_offers")
    op.drop_table("service_quotation_offers")
