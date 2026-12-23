"""Request and response shapes for the Resources hub.

The contract shared with the web and admin clients lives in these models: the
public `ResourceRead` family, the admin write models, and the constrained body
blocks. Validation that protects the browser (URL schemes, no HTML, block
shapes, lengths) happens here so no controller can forget it.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.resource_links import check_safe_url
from app.models.resource import (
    CTA_REQUIREMENTS,
    RESOURCE_AUDIENCES,
    RESOURCE_KINDS,
    RESOURCE_STATUSES,
    SECTION_KINDS,
    SUGGESTION_STATUSES,
    VIDEO_PROVIDERS,
)

ResourceKind = Literal["video", "guide", "spotlight", "tip", "update", "story", "faq"]
ResourceStatus = Literal["draft", "published", "archived"]
Audience = Literal["everyone", "shoppers", "product_vendors", "service_providers", "hybrid_vendors"]
CtaRequires = Literal["none", "signed_in", "vendor", "product_vendor", "service_provider"]
VideoProvider = Literal["cloudinary", "youtube", "vimeo", "file"]
SectionKind = Literal["featured", "collection", "latest", "popular", "for_you", "category", "kind"]
SuggestionStatus = Literal["new", "planned", "done", "dismissed"]

assert set(ResourceKind.__args__) == set(RESOURCE_KINDS)  # type: ignore[attr-defined]
assert set(ResourceStatus.__args__) == set(RESOURCE_STATUSES)  # type: ignore[attr-defined]
assert set(Audience.__args__) == set(RESOURCE_AUDIENCES)  # type: ignore[attr-defined]
assert set(CtaRequires.__args__) == set(CTA_REQUIREMENTS)  # type: ignore[attr-defined]
assert set(VideoProvider.__args__) == set(VIDEO_PROVIDERS)  # type: ignore[attr-defined]
assert set(SectionKind.__args__) == set(SECTION_KINDS)  # type: ignore[attr-defined]
assert set(SuggestionStatus.__args__) == set(SUGGESTION_STATUSES)  # type: ignore[attr-defined]

_SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_TAG = re.compile(r"^[a-z0-9][a-z0-9 &'-]{0,38}[a-z0-9]?$")
_FEATURE_KEY = re.compile(r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$")
_VISITOR_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
# Something a browser would parse as a tag or comment: "<a", "</p", "<!--".
_HTML = re.compile(r"<\s*/?\s*[A-Za-z!?]")
_MARKDOWN_LINK = re.compile(r"\[([^\]\n]{0,200})\]\(([^)\n]*)\)")


def _strip_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def check_inline_text(value: str) -> str:
    """Plain text with the contract's tiny markdown subset. Rejects HTML and
    links that are not https or site-relative."""
    cleaned = (value or "").strip()
    if _HTML.search(cleaned):
        raise ValueError("HTML isn't allowed here. Use **bold**, _italic_ or [a link](/path).")
    for match in _MARKDOWN_LINK.finditer(cleaned):
        check_safe_url(match.group(2), label="A link in the text")
    return cleaned


def as_utc(value: datetime | None) -> datetime | None:
    """A naive datetime from a form is taken as UTC, so it compares with now()."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=UTC)


def check_slug(value: str | None) -> str | None:
    value = _strip_or_none(value)
    if value is None:
        return None
    value = value.lower()
    if not _SLUG.match(value):
        raise ValueError("Use lowercase letters, digits and single hyphens, e.g. using-vouchers.")
    return value


def check_visitor_id(value: str | None) -> str | None:
    value = _strip_or_none(value)
    if value is None:
        return None
    if not _VISITOR_ID.match(value):
        raise ValueError("visitor_id must be 8-64 letters, digits, '-' or '_'.")
    return value


# --------------------------------------------------------------------------
# Body blocks
# --------------------------------------------------------------------------


class _Block(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ParagraphBlock(_Block):
    type: Literal["paragraph"]
    text: str = Field(min_length=1, max_length=4000)

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        return check_inline_text(value)


class HeadingBlock(_Block):
    type: Literal["heading"]
    text: str = Field(min_length=1, max_length=160)

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        return check_inline_text(value)


class TipBlock(_Block):
    type: Literal["tip"]
    text: str = Field(min_length=1, max_length=1000)

    @field_validator("text")
    @classmethod
    def _text(cls, value: str) -> str:
        return check_inline_text(value)


class StepItem(_Block):
    title: str = Field(min_length=1, max_length=160)
    text: str = Field(default="", max_length=2000)
    image_url: str | None = Field(default=None, max_length=600)

    @field_validator("title", "text")
    @classmethod
    def _inline(cls, value: str) -> str:
        return check_inline_text(value) if value else value

    @field_validator("image_url")
    @classmethod
    def _image(cls, value: str | None) -> str | None:
        value = _strip_or_none(value)
        return check_safe_url(value, label="Step image") if value else None


class StepsBlock(_Block):
    type: Literal["steps"]
    items: list[StepItem] = Field(min_length=1, max_length=20)


class ImageBlock(_Block):
    type: Literal["image"]
    url: str = Field(min_length=1, max_length=600)
    caption: str | None = Field(default=None, max_length=240)

    @field_validator("url")
    @classmethod
    def _url(cls, value: str) -> str:
        return check_safe_url(value, label="Image")

    @field_validator("caption")
    @classmethod
    def _caption(cls, value: str | None) -> str | None:
        value = _strip_or_none(value)
        return check_inline_text(value) if value else None


class ListBlock(_Block):
    type: Literal["list"]
    items: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(min_length=1, max_length=30)

    @field_validator("items")
    @classmethod
    def _items(cls, value: list[str]) -> list[str]:
        return [check_inline_text(item) for item in value]


class QAItem(_Block):
    q: str = Field(min_length=1, max_length=300)
    a: str = Field(min_length=1, max_length=3000)

    @field_validator("q", "a")
    @classmethod
    def _inline(cls, value: str) -> str:
        return check_inline_text(value)


class QABlock(_Block):
    type: Literal["qa"]
    items: list[QAItem] = Field(min_length=1, max_length=30)


BodyBlock = Annotated[
    ParagraphBlock | HeadingBlock | TipBlock | StepsBlock | ImageBlock | ListBlock | QABlock,
    Field(discriminator="type"),
]


def body_plain_text(blocks: list[dict]) -> str:
    """Searchable plain text of a validated body, markdown punctuation removed."""
    parts: list[str] = []
    for block in blocks or []:
        kind = block.get("type")
        if kind in {"paragraph", "heading", "tip"}:
            parts.append(block.get("text", ""))
        elif kind == "steps":
            for item in block.get("items", []):
                parts.extend([item.get("title", ""), item.get("text", "")])
        elif kind == "list":
            parts.extend(block.get("items", []))
        elif kind == "qa":
            for item in block.get("items", []):
                parts.extend([item.get("q", ""), item.get("a", "")])
        elif kind == "image":
            parts.append(block.get("caption") or "")
    text = " ".join(part for part in parts if part)
    text = _MARKDOWN_LINK.sub(lambda m: m.group(1), text)
    return re.sub(r"[*_]{1,2}", "", text)


# --------------------------------------------------------------------------
# Public reads
# --------------------------------------------------------------------------


class CategoryRef(BaseModel):
    id: uuid.UUID
    slug: str
    title: str


class ResourceVideo(BaseModel):
    provider: str
    embed_url: str | None = None
    video_url: str | None = None
    thumbnail_url: str | None = None
    width: int | None = None
    height: int | None = None
    duration_seconds: int | None = None


class ResourceCta(BaseModel):
    label: str
    href: str
    requires: str


class ResourceStats(BaseModel):
    views: int = 0
    helpful: int = 0
    not_helpful: int = 0


class ResourceRead(BaseModel):
    id: uuid.UUID
    slug: str
    kind: str
    title: str
    summary: str
    cover_image_url: str | None = None
    category: CategoryRef | None = None
    tags: list[str] = Field(default_factory=list)
    audiences: list[str] = Field(default_factory=list)
    is_featured: bool = False
    is_members_only: bool = False
    published_at: datetime | None = None
    updated_at: datetime
    reading_minutes: int | None = None
    duration_seconds: int | None = None
    video: ResourceVideo | None = None
    feature_key: str | None = None
    cta: ResourceCta | None = None
    stats: ResourceStats = Field(default_factory=ResourceStats)


class ResourceViewerState(BaseModel):
    bookmarked: bool | None = None
    feedback: Literal["helpful", "not_helpful"] | None = None


class ResourceDetail(ResourceRead):
    body: list[dict] = Field(default_factory=list)
    related: list[ResourceRead] = Field(default_factory=list)
    viewer: ResourceViewerState = Field(default_factory=ResourceViewerState)


class ResourceListResponse(BaseModel):
    items: list[ResourceRead]
    total: int
    limit: int
    offset: int


class ResourceItemsResponse(BaseModel):
    items: list[ResourceRead]


class CategoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    slug: str
    title: str
    description: str | None = None
    icon: str | None = None
    audience: str | None = None
    sort_order: int = 0
    is_active: bool = True


class CategoryWithCount(CategoryRead):
    count: int = 0


class KindCount(BaseModel):
    kind: str
    count: int


class HomeSection(BaseModel):
    id: uuid.UUID
    title: str
    subtitle: str | None = None
    kind: str
    resources: list[ResourceRead]


class ResourceHomeResponse(BaseModel):
    sections: list[HomeSection]
    categories: list[CategoryWithCount]
    kinds: list[KindCount]
    audience: list[str]


# --------------------------------------------------------------------------
# Public writes
# --------------------------------------------------------------------------


class VisitorPayload(BaseModel):
    visitor_id: str | None = None

    @field_validator("visitor_id")
    @classmethod
    def _visitor(cls, value: str | None) -> str | None:
        return check_visitor_id(value)


class PlayPayload(VisitorPayload):
    event: Literal["play", "complete"] = "play"


class FeedbackPayload(VisitorPayload):
    helpful: bool


class FeedbackCounts(BaseModel):
    helpful: int
    not_helpful: int


class SuggestionCreate(BaseModel):
    topic: str = Field(min_length=3, max_length=200)
    details: str | None = Field(default=None, max_length=1000)
    audience: Audience | None = None

    @field_validator("topic")
    @classmethod
    def _topic(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if len(cleaned) < 3:
            raise ValueError("Tell us a little more about the topic (at least 3 characters).")
        if _HTML.search(cleaned):
            raise ValueError("HTML isn't allowed here.")
        return cleaned

    @field_validator("details")
    @classmethod
    def _details(cls, value: str | None) -> str | None:
        value = _strip_or_none(value)
        if value and _HTML.search(value):
            raise ValueError("HTML isn't allowed here.")
        return value


# --------------------------------------------------------------------------
# Admin
# --------------------------------------------------------------------------


def _normalise_tags(value: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for raw in value or []:
        tag = " ".join((raw or "").strip().lower().split())
        if not tag:
            continue
        if len(tag) > 40 or not _TAG.match(tag):
            raise ValueError(f"Tag {raw!r} must be up to 40 lowercase letters, digits, spaces or hyphens.")
        if tag not in cleaned:
            cleaned.append(tag)
    if len(cleaned) > 10:
        raise ValueError("Use at most 10 tags.")
    return cleaned


def _normalise_audiences(value: list[str] | None) -> list[str]:
    cleaned: list[str] = []
    for audience in value or []:
        if audience not in cleaned:
            cleaned.append(audience)
    if not cleaned:
        raise ValueError("Choose at least one audience.")
    return cleaned


class ResourceWrite(BaseModel):
    """Create and PATCH body. On PATCH only the fields sent are applied.

    Unknown fields are ignored rather than refused, so an admin form that
    round-trips a whole AdminResource (id, stats, created_at, …) still saves;
    none of those can be written through here.
    """

    model_config = ConfigDict(extra="ignore")

    kind: ResourceKind | None = None
    status: ResourceStatus | None = None
    slug: str | None = Field(default=None, max_length=120)
    title: str | None = Field(default=None, min_length=1, max_length=160)
    summary: str | None = Field(default=None, max_length=400)
    body: list[BodyBlock] | None = Field(default=None, max_length=80)
    cover_image_url: str | None = Field(default=None, max_length=600)
    category_id: uuid.UUID | None = None
    tags: list[str] | None = None
    audiences: list[Audience] | None = None
    is_featured: bool | None = None
    is_members_only: bool | None = None
    published_at: datetime | None = None
    reading_minutes: int | None = Field(default=None, ge=1, le=120)
    duration_seconds: int | None = Field(default=None, ge=0, le=60 * 60 * 6)
    guide_video_id: uuid.UUID | None = None
    video_provider: VideoProvider | None = None
    video_url: str | None = Field(default=None, max_length=600)
    video_thumbnail_url: str | None = Field(default=None, max_length=600)
    video_public_id: str | None = Field(default=None, max_length=300)
    video_width: int | None = Field(default=None, ge=0, le=10_000)
    video_height: int | None = Field(default=None, ge=0, le=10_000)
    feature_key: str | None = Field(default=None, max_length=60)
    cta_label: str | None = Field(default=None, max_length=60)
    cta_href: str | None = Field(default=None, max_length=500)
    cta_requires: CtaRequires | None = None
    related_ids: list[uuid.UUID] | None = Field(default=None, max_length=12)
    sort_order: int | None = Field(default=None, ge=0, le=100_000)

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str | None) -> str | None:
        return check_slug(value)

    @field_validator("title")
    @classmethod
    def _title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("A title is required.")
        if _HTML.search(cleaned):
            raise ValueError("HTML isn't allowed in a title.")
        return cleaned

    @field_validator("summary")
    @classmethod
    def _summary(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if _HTML.search(cleaned):
            raise ValueError("HTML isn't allowed in a summary.")
        return cleaned

    @field_validator("cover_image_url", "video_thumbnail_url")
    @classmethod
    def _image(cls, value: str | None) -> str | None:
        value = _strip_or_none(value)
        return check_safe_url(value, label="Image") if value else None

    @field_validator("cta_href")
    @classmethod
    def _cta_href(cls, value: str | None) -> str | None:
        value = _strip_or_none(value)
        return check_safe_url(value, label="Button link") if value else None

    @field_validator("cta_label", "video_public_id", "video_url")
    @classmethod
    def _blank(cls, value: str | None) -> str | None:
        return _strip_or_none(value)

    @field_validator("feature_key")
    @classmethod
    def _feature_key(cls, value: str | None) -> str | None:
        value = _strip_or_none(value)
        if value is None:
            return None
        value = value.lower()
        if not _FEATURE_KEY.match(value):
            raise ValueError("Feature key: lowercase letters, digits and hyphens, e.g. saved-stores.")
        return value

    @field_validator("tags")
    @classmethod
    def _tags(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _normalise_tags(value)

    @field_validator("audiences")
    @classmethod
    def _audiences(cls, value: list[str] | None) -> list[str] | None:
        return None if value is None else _normalise_audiences(value)

    @field_validator("published_at")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return as_utc(value)


class ResourceCreate(ResourceWrite):
    kind: ResourceKind
    title: str = Field(min_length=1, max_length=160)


class PublishPayload(BaseModel):
    published_at: datetime | None = None

    @field_validator("published_at")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return as_utc(value)


class ReorderPayload(BaseModel):
    ids: list[uuid.UUID] = Field(min_length=1, max_length=1000)


class AdminResourceRead(ResourceDetail):
    status: str
    related_ids: list[uuid.UUID] = Field(default_factory=list)
    guide_video_id: uuid.UUID | None = None
    sort_order: int = 0
    created_at: datetime
    created_by: str | None = None
    category_id: uuid.UUID | None = None
    # The raw editable fields, so the admin form round-trips exactly what it saved.
    video_provider: str | None = None
    video_url: str | None = None
    video_thumbnail_url: str | None = None
    video_public_id: str | None = None
    video_width: int | None = None
    video_height: int | None = None
    cta_label: str | None = None
    cta_href: str | None = None
    cta_requires: str = "none"
    is_scheduled: bool = False


class AdminResourceList(BaseModel):
    items: list[AdminResourceRead]
    total: int


class CategoryWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slug: str | None = Field(default=None, max_length=80)
    title: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=400)
    icon: str | None = Field(default=None, max_length=60)
    audience: Audience | None = None
    sort_order: int | None = Field(default=None, ge=0, le=100_000)
    is_active: bool | None = None

    @field_validator("slug")
    @classmethod
    def _slug(cls, value: str | None) -> str | None:
        return check_slug(value)

    @field_validator("title", "description")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if _HTML.search(cleaned):
            raise ValueError("HTML isn't allowed here.")
        return cleaned

    @field_validator("icon")
    @classmethod
    def _icon(cls, value: str | None) -> str | None:
        value = _strip_or_none(value)
        if value and not re.match(r"^[A-Za-z0-9-]{1,60}$", value):
            raise ValueError("Icon must be an icon name such as compass or shopping-bag.")
        return value


class CategoryCreate(CategoryWrite):
    title: str = Field(min_length=1, max_length=120)


class AdminCategoryRead(CategoryRead):
    resource_count: int = 0
    published_count: int = 0
    #: Published resources in the category (same as published_count).
    count: int = 0
    created_at: datetime
    updated_at: datetime


class SectionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_ids: list[uuid.UUID] | None = Field(default=None, max_length=24)
    category_id: uuid.UUID | None = None
    kind: ResourceKind | None = None
    audience: Audience | None = None
    limit: int | None = Field(default=None, ge=1, le=24)


class SectionWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=120)
    subtitle: str | None = Field(default=None, max_length=240)
    kind: SectionKind | None = None
    config: SectionConfig | None = None
    sort_order: int | None = Field(default=None, ge=0, le=100_000)
    is_enabled: bool | None = None

    @field_validator("title", "subtitle")
    @classmethod
    def _text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if _HTML.search(cleaned):
            raise ValueError("HTML isn't allowed here.")
        return cleaned


class SectionCreate(SectionWrite):
    title: str = Field(min_length=1, max_length=120)
    kind: SectionKind


class AdminSectionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    subtitle: str | None = None
    kind: str
    config: dict
    sort_order: int
    is_enabled: bool
    created_at: datetime
    updated_at: datetime


class SuggestionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    topic: str
    details: str | None = None
    audience: str | None = None
    status: str
    from_signed_in_user: bool = False
    created_at: datetime
    updated_at: datetime


class SuggestionList(BaseModel):
    items: list[SuggestionRead]
    total: int


class SuggestionUpdate(BaseModel):
    status: SuggestionStatus


class AnalyticsTotals(BaseModel):
    views: int
    unique_viewers: int
    plays: int
    completions: int
    bookmarks: int
    helpful: int
    not_helpful: int


class AnalyticsTopResource(BaseModel):
    id: uuid.UUID
    title: str
    kind: str
    views: int
    plays: int
    completion_rate: float | None
    helpful_rate: float | None


class AnalyticsTitleViews(BaseModel):
    title: str
    views: int


class AnalyticsKindViews(BaseModel):
    kind: str
    views: int


class AnalyticsAudienceViews(BaseModel):
    audience: str
    views: int


class AnalyticsTermCount(BaseModel):
    term: str
    count: int


class AnalyticsLowHelpful(BaseModel):
    id: uuid.UUID
    title: str
    helpful: int
    not_helpful: int


class AnalyticsDaily(BaseModel):
    date: date
    views: int
    plays: int


class ResourceAnalytics(BaseModel):
    days: int
    totals: AnalyticsTotals
    top_resources: list[AnalyticsTopResource]
    by_category: list[AnalyticsTitleViews]
    by_kind: list[AnalyticsKindViews]
    by_audience: list[AnalyticsAudienceViews]
    zero_result_searches: list[AnalyticsTermCount]
    low_helpful: list[AnalyticsLowHelpful]
    daily: list[AnalyticsDaily]
