"""Let a quotation thread carry the photograph of the job.

A brief is words about work, and words are not enough to price with. "Paint
my living room" and a picture of the living room are different requests, and a
provider answering the first is guessing at the ceiling height, the state of
the walls and how much furniture has to move. Every trade that quotes asks for
a photograph; until now the thread had nowhere to put one, so the conversation
left ODOS for WhatsApp at exactly the moment a price was being agreed.

Either side may attach. A provider sending back a sketch, a materials list or
a measured drawing is answering a question that paragraphs cannot, so
`actor_role` records which side a file came from rather than assuming
customer.

Files are stored as URLs from the chat attachment pipeline, which already
validates both images and documents by magic bytes. `file_kind` is what the
client branches on to decide between rendering a picture and offering a
download; `file_name` exists only so a document has something to label that
download with.

Revision ID: e1f2a3quotation_attachments
Revises: d0e1f2provider_changes_requested
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "e1f2a3quotation_attachments"
down_revision = "d0e1f2provider_changes_requested"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "service_quotation_attachments",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("quotation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("uploaded_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("actor_role", sa.String(length=20), nullable=False),
        sa.Column("file_url", sa.String(length=600), nullable=False),
        sa.Column(
            "file_kind",
            sa.String(length=20),
            nullable=False,
            server_default="image",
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
            ["quotation_id"], ["service_quotations.id"], ondelete="CASCADE"
        ),
        # SET NULL, not CASCADE: a deleted account must not silently remove
        # evidence from a thread the other side is still relying on.
        sa.ForeignKeyConstraint(["uploaded_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint(
            "actor_role IN ('customer','provider')",
            name="ck_quotation_attachments_actor_role",
        ),
        sa.CheckConstraint(
            "file_kind IN ('image','file')", name="ck_quotation_attachments_file_kind"
        ),
    )
    op.create_index(
        "ix_quotation_attachments_quotation",
        "service_quotation_attachments",
        ["quotation_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_quotation_attachments_quotation",
        table_name="service_quotation_attachments",
    )
    op.drop_table("service_quotation_attachments")
