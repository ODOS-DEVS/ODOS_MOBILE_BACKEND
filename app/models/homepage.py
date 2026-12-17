"""The arrangement of the storefront home page.

Which sections appear, in what order, under what headings and showing how
many items. Everything *in* those sections -- campaigns, banners, flash
events, categories, markets, products -- is already administrable through its
own screens. What was not administrable was the page itself: changing the
order of two sections, or hiding one for a week, meant a developer and a
release.

A layout is stored whole rather than as a row per section. The thing an
administrator reasons about is "the home page", they publish it as one unit,
and rolling back half an arrangement is never what anybody wants. It also
means a section added to the storefront later does not need a migration: it
simply has no entry, and the storefront uses its own default for it.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

#: Working copy. Exactly one of these exists; it is what the admin screen edits.
LAYOUT_DRAFT = "draft"
#: Live, or scheduled to be. Several may exist; see `resolve_effective_layout`.
LAYOUT_PUBLISHED = "published"
#: Superseded. Kept so a bad publish can be read back and restored.
LAYOUT_ARCHIVED = "archived"

LAYOUT_STATUSES = (LAYOUT_DRAFT, LAYOUT_PUBLISHED, LAYOUT_ARCHIVED)


class HomepageLayout(Base):
    __tablename__ = "homepage_layouts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)

    status: Mapped[str] = mapped_column(
        String(20), default=LAYOUT_DRAFT, server_default=LAYOUT_DRAFT, nullable=False, index=True
    )

    #: The ordered sections. Validated against `HomepageLayoutWrite` before it
    #: ever reaches here, so nothing unparseable is stored; the storefront
    #: still treats it defensively, because a column nobody can constrain is a
    #: column that will eventually hold something surprising.
    sections: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)

    #: When this arrangement should take over, and when it should stop.
    #:
    #: Both null means "the standing arrangement" -- the one in force whenever
    #: no scheduled layout applies. That is what makes "Black Friday week, then
    #: back to normal" a single publish rather than a diary note to undo it.
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    #: What this change was for, in the admin's own words. Shown in history.
    note: Mapped[str | None] = mapped_column(String(200), nullable=True)

    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_by_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        # Resolving the live layout asks for published rows ordered by their
        # start time, on every cold cache fill of the home page.
        Index("ix_homepage_layouts_status_starts_at", "status", "starts_at"),
    )

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<HomepageLayout {self.status} sections={len(self.sections or [])}>"
