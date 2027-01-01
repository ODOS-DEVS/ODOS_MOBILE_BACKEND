"""Replies the support team keeps to use again.

Revision ID: c6d7e8savedreplies
Revises: b5c6d7supportemail
"""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c6d7e8savedreplies"
down_revision = "b5c6d7supportemail"
branch_labels = None
depends_on = None

#: Something to start from. {name} becomes the customer's first name.
FIRST_REPLIES = (
    (
        "Ask for the order number",
        "Hello {name},\n\nThank you for writing to us. Please send us your order number, or the phone number you "
        "ordered with, so we can look into it.",
    ),
    (
        "We are looking into it",
        "Hello {name},\n\nThank you for telling us. We are looking into it and will write to you again as soon as we "
        "have an answer.",
    ),
    (
        "Ask for a photo",
        "Hello {name},\n\nWe are sorry about this. Please send us a clear photo of the item and of the package it "
        "came in, so we can sort it out with the shop.",
    ),
    (
        "Is it sorted out?",
        "Hello {name},\n\nWe wanted to check that everything is sorted out now. If anything is still wrong, just "
        "answer this message.",
    ),
)


def upgrade() -> None:
    table = op.create_table(
        "support_saved_replies",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("title", sa.String(80), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.bulk_insert(table, [{"id": uuid.uuid4(), "title": title, "body": body} for title, body in FIRST_REPLIES])


def downgrade() -> None:
    op.drop_table("support_saved_replies")
