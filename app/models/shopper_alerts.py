"""Saved searches and price-drop alerts: things a shopper asked us to watch.

Both are scoped to one account and never shared. The notices they produce go
through the existing in-app notification table (`notification_events`) and,
where the shopper allows it, push — never email or SMS.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

SAVED_SEARCH_SCOPES = ("products", "services")


class SavedSearch(Base):
    """A query plus filters the shopper wants to come back to.

    `query_key` is a hash of the normalised query, scope and filters, so saving
    the same search twice returns the first save instead of a duplicate row.
    """

    __tablename__ = "saved_searches"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    query: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default="")
    scope: Mapped[str] = mapped_column(String(20), nullable=False, default="products", server_default="products")
    filters: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb"))
    query_key: Mapped[str] = mapped_column(String(64), nullable=False)
    alerts_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    #: The "new since" boundary for the digest: items created after this are new.
    last_checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    #: At most one digest a day per saved search.
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("scope IN ('products', 'services')", name="ck_saved_searches_scope"),
        UniqueConstraint("user_id", "query_key", name="uq_saved_searches_user_query_key"),
        Index("ix_saved_searches_alert_due", "last_checked_at", postgresql_where=text("alerts_enabled")),
    )


class PriceAlert(Base):
    """"Tell me if the price drops" for one product.

    `price_at_subscription` is the effective price (sale, flash and campaign
    prices included) when the shopper asked. A notice goes out only below both
    that and `last_notified_price`, so the same drop is never announced twice.
    """

    __tablename__ = "price_alerts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    product_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    price_at_subscription: Mapped[float] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=False)
    last_notified_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint("price_at_subscription >= 0", name="ck_price_alerts_price_non_negative"),
        UniqueConstraint("user_id", "product_id", name="uq_price_alerts_user_product"),
        Index("ix_price_alerts_active_product", "product_id", postgresql_where=text("is_active")),
    )
