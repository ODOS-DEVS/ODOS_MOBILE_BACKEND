"""Give a disputed booking something an administrator can actually read.

A booking could already be `disputed`, and an admin endpoint could already
settle it either way -- releasing the hold to the provider or returning it to
the customer. What was missing was everything in between. The complaint itself
lived in a status-event note, the provider had no route to answer it, and
neither side could file a photograph. Somebody was being asked to decide where
real money goes from a status and one line of free text.

Two tables. `booking_disputes` is the case: what the customer says went wrong,
what they want done about it, the provider's reply, and how it was settled.
`booking_dispute_evidence` is what either side filed to back their account --
images and documents through the same validated pipeline the quotation thread
uses.

`reason_code` is a short vocabulary rather than free text alone, because
"how often is work left unfinished" is a question operations will ask and
prose cannot answer. The prose is still there in `description`; the code only
makes the common cases countable.

One open dispute per booking, enforced by a partial unique index rather than a
plain constraint: a booking settled once and disputed again later is a real
sequence, and the record of the first argument has to survive the second.

Resolution reuses the escrow vocabulary -- `completed` releases to the
provider, `cancelled` returns to the customer -- so the dispute desk and the
money are describing the same event with the same words.

Revision ID: f2a3b4booking_disputes
Revises: e1f2a3quotation_attachments
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "f2a3b4booking_disputes"
down_revision = "e1f2a3quotation_attachments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "booking_disputes",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("reference", sa.String(length=30), nullable=False),
        sa.Column("booking_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("raised_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("raised_by_role", sa.String(length=20), nullable=False),
        sa.Column("reason_code", sa.String(length=40), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("desired_outcome", sa.String(length=40), nullable=True),
        sa.Column("respondent_statement", sa.Text(), nullable=True),
        sa.Column(
            "respondent_responded_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column(
            "status", sa.String(length=20), nullable=False, server_default="open"
        ),
        sa.Column("resolution", sa.String(length=20), nullable=True),
        sa.Column("resolution_note", sa.Text(), nullable=True),
        sa.Column("resolved_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["booking_id"], ["bookings.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["raised_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["resolved_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.CheckConstraint(
            "status IN ('open','resolved','withdrawn')",
            name="ck_booking_disputes_status",
        ),
        sa.CheckConstraint(
            "resolution IS NULL OR resolution IN ('completed','cancelled')",
            name="ck_booking_disputes_resolution",
        ),
        sa.CheckConstraint(
            "raised_by_role IN ('customer','provider')",
            name="ck_booking_disputes_raised_by_role",
        ),
    )
    op.create_index(
        "ix_booking_disputes_reference", "booking_disputes", ["reference"], unique=True
    )
    op.create_index("ix_booking_disputes_booking_id", "booking_disputes", ["booking_id"])
    op.create_index("ix_booking_disputes_status", "booking_disputes", ["status"])
    op.create_index(
        "ix_booking_disputes_status_created",
        "booking_disputes",
        ["status", "created_at"],
    )
    # One live argument per booking; settled ones stay for the record.
    op.create_index(
        "uq_booking_disputes_one_open",
        "booking_disputes",
        ["booking_id"],
        unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )

    op.create_table(
        "booking_dispute_evidence",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("dispute_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("uploaded_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_role", sa.String(length=20), nullable=False),
        sa.Column("file_url", sa.String(length=600), nullable=False),
        sa.Column(
            "file_kind", sa.String(length=20), nullable=False, server_default="image"
        ),
        sa.Column("file_name", sa.String(length=255), nullable=True),
        sa.Column("caption", sa.String(length=300), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["dispute_id"], ["booking_disputes.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["uploaded_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.CheckConstraint(
            "actor_role IN ('customer','provider','admin')",
            name="ck_dispute_evidence_actor_role",
        ),
        sa.CheckConstraint(
            "file_kind IN ('image','file')", name="ck_dispute_evidence_file_kind"
        ),
    )
    op.create_index(
        "ix_dispute_evidence_dispute",
        "booking_dispute_evidence",
        ["dispute_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_dispute_evidence_dispute", table_name="booking_dispute_evidence"
    )
    op.drop_table("booking_dispute_evidence")
    op.drop_index("uq_booking_disputes_one_open", table_name="booking_disputes")
    op.drop_index("ix_booking_disputes_status_created", table_name="booking_disputes")
    op.drop_index("ix_booking_disputes_status", table_name="booking_disputes")
    op.drop_index("ix_booking_disputes_booking_id", table_name="booking_disputes")
    op.drop_index("ix_booking_disputes_reference", table_name="booking_disputes")
    op.drop_table("booking_disputes")
