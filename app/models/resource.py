"""The Resources hub: Odos's explore-and-learn library for the website.

One `Resource` is one piece of content — a guided video, a quick guide, a
feature spotlight, a tip, an update, an FAQ. Videos deliberately reuse
`guide_videos` (optional `guide_video_id`) so the mobile app's guided videos
and the website's Watch shelf share one asset and one upload flow, instead of
two management areas drifting apart.

The body is a constrained list of JSON blocks validated by
`app.schemas.resource` — never HTML — so nothing an administrator types can
become markup in a shopper's browser.

Engagement tables (`resource_views`, `resource_feedback`, …) store a keyed
hash of the visitor, never an IP address or a raw browser id, and analytics
read them only in aggregate.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

RESOURCE_KINDS = ("video", "guide", "spotlight", "tip", "update", "story", "faq")
RESOURCE_STATUSES = ("draft", "published", "archived")
RESOURCE_AUDIENCES = (
    "everyone",
    "shoppers",
    "product_vendors",
    "service_providers",
    "hybrid_vendors",
)
CTA_REQUIREMENTS = ("none", "signed_in", "vendor", "product_vendor", "service_provider")
VIDEO_PROVIDERS = ("cloudinary", "youtube", "vimeo", "file")
SECTION_KINDS = ("featured", "collection", "latest", "popular", "for_you", "category", "kind")
SUGGESTION_STATUSES = ("new", "planned", "done", "dismissed")
PLAY_EVENTS = ("play", "complete")

# Weighted full-text document. Every function here is IMMUTABLE (the regconfig
# is a constant), which is what Postgres requires of a stored generated column.
# `search_keywords` (tags + feature key) and `body_text` are plain-text columns
# the application derives on every write, because array_to_string and JSONB
# traversal are not immutable and cannot appear in the expression itself.
SEARCH_VECTOR_SQL = (
    "setweight(to_tsvector('english'::regconfig, coalesce(title, '')), 'A') || "
    "setweight(to_tsvector('english'::regconfig, coalesce(summary, '') || ' ' || "
    "coalesce(search_keywords, '')), 'B') || "
    "setweight(to_tsvector('english'::regconfig, coalesce(body_text, '')), 'C')"
)


def _quoted(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


class ResourceCategory(Base):
    __tablename__ = "resource_categories"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(80), nullable=False, unique=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(String(400), nullable=True)
    #: A lucide icon name the web renders; free text so design can change icons
    #: without a deploy here.
    icon: Mapped[str | None] = mapped_column(String(60), nullable=True)
    #: Who this category is mostly for — a hint for the UI, not access control.
    audience: Mapped[str | None] = mapped_column(String(30), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class Resource(Base):
    __tablename__ = "resources"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft", server_default="draft")

    title: Mapped[str] = mapped_column(String(160), nullable=False)
    summary: Mapped[str] = mapped_column(String(400), nullable=False, default="", server_default="")
    body: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    #: Plain text of `body`, derived on write; feeds search (weight C).
    body_text: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    #: Tags and feature key as one string, derived on write; feeds search (weight B).
    search_keywords: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    search_vector = mapped_column(TSVECTOR, Computed(SEARCH_VECTOR_SQL, persisted=True), nullable=True)

    cover_image_url: Mapped[str | None] = mapped_column(String(600), nullable=True)
    category_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("resource_categories.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    tags: Mapped[list[str]] = mapped_column(
        ARRAY(String(40)), nullable=False, default=list, server_default="{}"
    )
    audiences: Mapped[list[str]] = mapped_column(
        ARRAY(String(30)), nullable=False, default=lambda: ["everyone"], server_default="{everyone}"
    )
    is_featured: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    is_members_only: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    #: May be in the future: a scheduled resource is published but not yet public.
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reading_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # --- Video -----------------------------------------------------------
    #: Reuse a guided video's asset. SET NULL so deleting the guided video
    #: leaves the resource as an (unplayable) record rather than vanishing.
    guide_video_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("guide_videos.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    video_provider: Mapped[str | None] = mapped_column(String(20), nullable=True)
    video_url: Mapped[str | None] = mapped_column(String(600), nullable=True)
    #: Derived server-side from `video_url` for YouTube/Vimeo; never admin input.
    video_embed_url: Mapped[str | None] = mapped_column(String(600), nullable=True)
    video_thumbnail_url: Mapped[str | None] = mapped_column(String(600), nullable=True)
    video_public_id: Mapped[str | None] = mapped_column(String(300), nullable=True)
    video_width: Mapped[int | None] = mapped_column(Integer, nullable=True)
    video_height: Mapped[int | None] = mapped_column(Integer, nullable=True)

    feature_key: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)
    cta_label: Mapped[str | None] = mapped_column(String(60), nullable=True)
    cta_href: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cta_requires: Mapped[str] = mapped_column(String(30), nullable=False, default="none", server_default="none")
    related_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, default=list, server_default="{}"
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(f"kind IN ({_quoted(RESOURCE_KINDS)})", name="ck_resources_kind"),
        CheckConstraint(f"status IN ({_quoted(RESOURCE_STATUSES)})", name="ck_resources_status"),
        CheckConstraint(
            f"cta_requires IN ({_quoted(CTA_REQUIREMENTS)})", name="ck_resources_cta_requires"
        ),
        CheckConstraint(
            f"video_provider IS NULL OR video_provider IN ({_quoted(VIDEO_PROVIDERS)})",
            name="ck_resources_video_provider",
        ),
        # Serves every public read: "published and already live, newest first".
        Index("ix_resources_status_published_at", "status", "published_at"),
        Index("ix_resources_tags", "tags", postgresql_using="gin"),
        Index("ix_resources_audiences", "audiences", postgresql_using="gin"),
        Index("ix_resources_search_vector", "search_vector", postgresql_using="gin"),
    )


class ResourceSection(Base):
    """An admin-arranged row on the Resources home page."""

    __tablename__ = "resource_sections"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    subtitle: Mapped[str | None] = mapped_column(String(240), nullable=True)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    #: {resource_ids?, category_id?, kind?, audience?, limit?} — validated by
    #: the admin schema for the section's kind.
    config: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(f"kind IN ({_quoted(SECTION_KINDS)})", name="ck_resource_sections_kind"),
    )


class ResourceBookmark(Base):
    __tablename__ = "resource_bookmarks"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    resource_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("resources.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("user_id", "resource_id", name="uq_resource_bookmarks_user_resource"),
    )


class ResourceFeedback(Base):
    """One "was this helpful?" vote per voter per resource, changeable.

    `voter_key` is a keyed hash of either the account or the anonymous
    browser id, so a vote can be found again and changed without the table
    holding anything that identifies a person.
    """

    __tablename__ = "resource_feedback"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    resource_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("resources.id", ondelete="CASCADE"), nullable=False
    )
    voter_key: Mapped[str] = mapped_column(String(64), nullable=False)
    helpful: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("resource_id", "voter_key", name="uq_resource_feedback_voter"),
    )


class ResourceView(Base):
    """One row per resource, viewer and day — a view is counted once a day.

    `user_id` is kept (for a signed-in viewer only) because "recently viewed"
    is a feature that viewer asked for; analytics never read it.
    """

    __tablename__ = "resource_views"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    resource_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("resources.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True
    )
    viewer_key: Mapped[str] = mapped_column(String(64), nullable=False)
    #: The viewer's most specific audience at the time, for aggregate reporting:
    #: guests | shoppers | product_vendors | service_providers | hybrid_vendors.
    viewer_audience: Mapped[str] = mapped_column(String(30), nullable=False, default="guests")
    view_date: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    last_viewed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("resource_id", "viewer_key", "view_date", name="uq_resource_views_daily"),
        Index("ix_resource_views_view_date", "view_date"),
        Index("ix_resource_views_user_recent", "user_id", "last_viewed_at"),
        Index("ix_resource_views_resource_date", "resource_id", "view_date"),
    )


class ResourcePlayEvent(Base):
    """Video play / completion, deduplicated per viewer, event and day."""

    __tablename__ = "resource_play_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    resource_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("resources.id", ondelete="CASCADE"), nullable=False
    )
    viewer_key: Mapped[str] = mapped_column(String(64), nullable=False)
    event: Mapped[str] = mapped_column(String(10), nullable=False)
    event_date: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(f"event IN ({_quoted(PLAY_EVENTS)})", name="ck_resource_play_events_event"),
        UniqueConstraint(
            "resource_id", "viewer_key", "event", "event_date", name="uq_resource_play_events_daily"
        ),
        Index("ix_resource_play_events_date", "event_date"),
    )


class ResourceSearchMiss(Base):
    """A search that found nothing: the term (lowercased) and a daily count.

    The admin's best signal for what to write next. No user, no visitor id.
    """

    __tablename__ = "resource_search_misses"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    term: Mapped[str] = mapped_column(String(80), nullable=False)
    day: Mapped[date] = mapped_column(Date, nullable=False)
    count: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")

    __table_args__ = (
        UniqueConstraint("term", "day", name="uq_resource_search_misses_term_day"),
        Index("ix_resource_search_misses_day", "day"),
    )


class ResourceSuggestion(Base):
    """"What should we explain next?" — a topic request from the public site."""

    __tablename__ = "resource_suggestions"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    topic: Mapped[str] = mapped_column(String(200), nullable=False)
    details: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    audience: Mapped[str | None] = mapped_column(String(30), nullable=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="new", server_default="new")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        CheckConstraint(
            f"status IN ({_quoted(SUGGESTION_STATUSES)})", name="ck_resource_suggestions_status"
        ),
        Index("ix_resource_suggestions_status_created", "status", "created_at"),
    )
