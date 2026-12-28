"""Saved searches, price-drop alerts, and trigram search support.

Revision ID: y7z8a9searchalerts
Revises: x6y7z8resourceshub

Additive only.

Tables
------
`saved_searches` — a shopper's query plus filters, with an alerts switch and
the two timestamps the daily digest needs (`last_checked_at` is the "new since"
boundary, `last_notified_at` enforces at most one notice a day).

`price_alerts` — one row per (shopper, product). `price_at_subscription` is the
effective price the shopper saw when they asked; a notice goes out only when the
price falls below both it and the last price we already told them about, so a
shopper is never told about the same drop twice.

pg_trgm
-------
"Did you mean" ranks corrections with `similarity()`. The extension is created
if the server offers it and the role may create it (it is a trusted extension
from Postgres 13, so a database owner can). Inside a savepoint: a managed
database that refuses it must not fail the deploy. The application checks for
the extension at runtime and falls back to an edit-distance ranking in Python,
so both outcomes work. When it is present, trigram indexes are added on the
lowercased product and service titles, which the existing ILIKE '%term%'
searches can use.
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "y7z8a9searchalerts"
down_revision = "x6y7z8resourceshub"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

TRGM_INDEXES = (
    ("ix_products_title_trgm", "products", "lower(title)"),
    ("ix_services_title_trgm", "services", "lower(title)"),
)


def _try_enable_trgm(bind) -> bool:
    available = bind.execute(
        text("SELECT 1 FROM pg_available_extensions WHERE name = 'pg_trgm'")
    ).scalar()
    if not available:
        logger.warning("pg_trgm is not available on this server; did-you-mean uses the fallback.")
        return False
    savepoint = bind.begin_nested()
    try:
        bind.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        savepoint.commit()
    except Exception:  # noqa: BLE001 - any refusal leaves the fallback in charge
        savepoint.rollback()
        logger.warning("Could not create pg_trgm; did-you-mean uses the fallback.", exc_info=True)
        return False
    return True


def upgrade() -> None:
    bind = op.get_bind()

    op.create_table(
        "saved_searches",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(80), nullable=True),
        sa.Column("query", sa.String(120), nullable=False, server_default=""),
        sa.Column("scope", sa.String(20), nullable=False, server_default="products"),
        sa.Column("filters", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("query_key", sa.String(64), nullable=False),
        sa.Column("alerts_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("scope IN ('products', 'services')", name="ck_saved_searches_scope"),
        sa.UniqueConstraint("user_id", "query_key", name="uq_saved_searches_user_query_key"),
    )
    op.create_index("ix_saved_searches_user_id", "saved_searches", ["user_id"])
    op.create_index(
        "ix_saved_searches_alert_due",
        "saved_searches",
        ["last_checked_at"],
        postgresql_where=sa.text("alerts_enabled"),
    )

    op.create_table(
        "price_alerts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "product_id",
            sa.String(100),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("price_at_subscription", sa.Numeric(12, 2), nullable=False),
        sa.Column("last_notified_price", sa.Numeric(12, 2), nullable=True),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("price_at_subscription >= 0", name="ck_price_alerts_price_non_negative"),
        sa.UniqueConstraint("user_id", "product_id", name="uq_price_alerts_user_product"),
    )
    op.create_index("ix_price_alerts_user_id", "price_alerts", ["user_id"])
    op.create_index(
        "ix_price_alerts_active_product",
        "price_alerts",
        ["product_id"],
        postgresql_where=sa.text("is_active"),
    )

    if _try_enable_trgm(bind):
        for name, table, expression in TRGM_INDEXES:
            bind.execute(
                text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} USING gin ({expression} gin_trgm_ops)")
            )


def downgrade() -> None:
    for name, _table, _expression in TRGM_INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
    # The extension is left in place: other objects may have come to depend on it.
    op.drop_index("ix_price_alerts_active_product", table_name="price_alerts")
    op.drop_index("ix_price_alerts_user_id", table_name="price_alerts")
    op.drop_table("price_alerts")
    op.drop_index("ix_saved_searches_alert_due", table_name="saved_searches")
    op.drop_index("ix_saved_searches_user_id", table_name="saved_searches")
    op.drop_table("saved_searches")
