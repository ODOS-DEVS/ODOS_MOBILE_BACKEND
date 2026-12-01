"""Let a chat thread say which service it is about.

`chat_threads` could already carry a product -- id, title and image -- so a
shopper's message arrived with "I'm asking about this item" attached. A
service enquiry had no equivalent, so someone asking a plumber about a
specific job sent a bare message and the provider had to start by asking what
it was regarding.

These three columns mirror the product ones exactly, including denormalising
the title and image: a thread has to keep reading correctly after the listing
is renamed, paused or deleted, which is also why the FK is ON DELETE SET NULL
rather than CASCADE -- deleting a listing must not delete the conversation
about it.

All nullable. Every existing thread reads unchanged, as the product-only
conversation it was.

Revision ID: v5j6r74j6r74
Revises: u4i5q63i5q63
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "v5j6r74j6r74"
down_revision = "u4i5q63i5q63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chat_threads", sa.Column("service_id", sa.String(length=100), nullable=True))
    op.add_column("chat_threads", sa.Column("service_title", sa.String(length=255), nullable=True))
    op.add_column("chat_threads", sa.Column("service_image_url", sa.String(length=500), nullable=True))
    op.create_foreign_key(
        "fk_chat_threads_service_id",
        "chat_threads",
        "services",
        ["service_id"],
        ["id"],
        ondelete="SET NULL",
    )
    # "Which enquiries are about this listing" is the question a provider asks;
    # everything else reads one thread at a time.
    op.create_index("ix_chat_threads_service_id", "chat_threads", ["service_id"])


def downgrade() -> None:
    op.drop_index("ix_chat_threads_service_id", table_name="chat_threads")
    op.drop_constraint("fk_chat_threads_service_id", "chat_threads", type_="foreignkey")
    op.drop_column("chat_threads", "service_image_url")
    op.drop_column("chat_threads", "service_title")
    op.drop_column("chat_threads", "service_id")
