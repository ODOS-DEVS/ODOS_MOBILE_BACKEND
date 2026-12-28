"""Shapes for the home page arrangement, and the rules that keep it safe.

Everything an administrator can save passes through `HomepageLayoutWrite`.
That is deliberate: the storefront reads this straight into its render order,
so a layout that validates is a layout that renders, and the only way to be
sure of that is to refuse the ones that would not.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

#: Every section the storefront knows how to render, in its built-in order.
#:
#: This tuple is the contract between three codebases. A key here that the
#: storefront does not implement renders nothing; a storefront section missing
#: from here can never be administered. Adding one means adding it in both
#: places -- which is why the storefront also falls back to its own order for
#: any section the layout does not mention, so the two can be deployed apart.
HOMEPAGE_SECTION_KEYS: tuple[str, ...] = (
    "hero",
    "categories",
    "deals",
    "promo_banners",
    "stores",
    "campaigns",
    "feed",
    "recently_viewed",
    "new_arrivals",
    "services",
    "markets",
    "how_it_works",
    "faq",
)

#: Human labels, so the admin screen does not have to carry its own copy of
#: the vocabulary and drift from it.
HOMEPAGE_SECTION_LABELS: dict[str, str] = {
    "hero": "Hero",
    "categories": "Shop by category",
    "deals": "Deals",
    "promo_banners": "Promotional banners",
    "stores": "Stores",
    "campaigns": "Campaigns",
    "feed": "Personalised rows",
    "recently_viewed": "Recently viewed",
    "new_arrivals": "New arrivals",
    "services": "Services",
    "markets": "Shop by market",
    "how_it_works": "How it works",
    "faq": "FAQ",
}

#: Sections whose item count an administrator can set. The rest show a fixed
#: shape -- a hero is one hero, an FAQ is its six questions -- and offering a
#: number for them would be a control that does nothing.
SECTIONS_WITH_LIMIT: frozenset[str] = frozenset(
    {"categories", "deals", "stores", "campaigns", "feed", "recently_viewed", "new_arrivals", "services", "markets"}
)

#: Sections that accept a hand-picked list, and what the list holds.
SECTION_FEATURED_KIND: dict[str, str] = {
    "categories": "category_slug",
    "stores": "store_id",
    "new_arrivals": "product_id",
    "deals": "product_id",
}

MAX_LIMIT = 24
MAX_FEATURED = 12


class HomepageSectionConfig(BaseModel):
    """One section's settings. Position in the list is its position on the page."""

    key: str
    enabled: bool = True
    #: Null means "use the storefront's own wording", which is what keeps copy
    #: edits optional rather than something every layout must restate.
    title: str | None = Field(default=None, max_length=80)
    subtitle: str | None = Field(default=None, max_length=200)
    limit: int | None = Field(default=None, ge=1, le=MAX_LIMIT)
    #: Hand-picked ids or slugs to show first. The storefront still filters
    #: them against what is actually sellable, so a pinned item that has since
    #: been delisted disappears rather than 404ing.
    featured: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)

    @field_validator("key")
    @classmethod
    def _known_key(cls, value: str) -> str:
        if value not in HOMEPAGE_SECTION_KEYS:
            raise ValueError(
                f"unknown section '{value}'. Known sections: {', '.join(HOMEPAGE_SECTION_KEYS)}"
            )
        return value

    @field_validator("title", "subtitle")
    @classmethod
    def _blank_is_default(cls, value: str | None) -> str | None:
        # An admin clearing the box means "use the default wording", not
        # "render an empty heading".
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("featured")
    @classmethod
    def _sane_featured(cls, value: list[str]) -> list[str]:
        cleaned = [item.strip() for item in value if item and item.strip()]
        if len(cleaned) > MAX_FEATURED:
            raise ValueError(f"at most {MAX_FEATURED} featured items per section")
        if any(len(item) > 120 for item in cleaned):
            raise ValueError("featured ids must be 120 characters or fewer")
        # Pinning the same thing twice would show it twice.
        return list(dict.fromkeys(cleaned))

    @model_validator(mode="after")
    def _settings_match_the_section(self) -> HomepageSectionConfig:
        if self.limit is not None and self.key not in SECTIONS_WITH_LIMIT:
            raise ValueError(f"'{self.key}' does not show a list, so it has no item limit")
        if self.featured and self.key not in SECTION_FEATURED_KIND:
            raise ValueError(f"'{self.key}' does not support hand-picked items")
        return self


class HomepageLayoutWrite(BaseModel):
    """What an administrator saves. Order of `sections` is order on the page."""

    sections: list[HomepageSectionConfig]
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    note: str | None = Field(default=None, max_length=200)

    @field_validator("sections")
    @classmethod
    def _no_duplicates(cls, value: list[HomepageSectionConfig]) -> list[HomepageSectionConfig]:
        keys = [section.key for section in value]
        duplicates = {key for key in keys if keys.count(key) > 1}
        if duplicates:
            raise ValueError(f"a section can only appear once: {', '.join(sorted(duplicates))}")
        return value

    @model_validator(mode="after")
    def _publishable(self) -> HomepageLayoutWrite:
        # A layout with nothing switched on is a blank home page. Refusing it
        # here is the difference between "that setting is not allowed" and a
        # marketplace whose front door is empty until somebody notices.
        if self.sections and not any(section.enabled for section in self.sections):
            raise ValueError("at least one section must be enabled")
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            raise ValueError("the end of a schedule must come after its start")
        return self


class HomepageSectionRead(BaseModel):
    """One section as the storefront reads it."""

    key: str
    enabled: bool
    title: str | None = None
    subtitle: str | None = None
    limit: int | None = None
    featured: list[str] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class HomepageLayoutRead(BaseModel):
    """The arrangement in force, as the storefront reads it.

    Carries no draft, no history and no admin identities: this endpoint is
    public, and who arranged the home page is nobody else's business.
    """

    sections: list[HomepageSectionRead]
    #: Lets a client tell "nothing published yet, use your defaults" from
    #: "published, and it says show nothing" without inspecting the array.
    is_default: bool = False
    updated_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


class AdminHomepageLayoutRead(BaseModel):
    """One stored layout, with the parts only administrators should see."""

    id: str
    status: str
    sections: list[HomepageSectionRead]
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    note: str | None = None
    published_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


class AdminHomepageWorkspaceRead(BaseModel):
    """Everything the admin screen needs in one call.

    The draft being edited, what shoppers are seeing right now, what is
    scheduled behind it, and the vocabulary of sections -- so the screen never
    hard-codes a list that could drift from the backend's.
    """

    draft: AdminHomepageLayoutRead
    live: AdminHomepageLayoutRead | None = None
    scheduled: list[AdminHomepageLayoutRead] = Field(default_factory=list)
    history: list[AdminHomepageLayoutRead] = Field(default_factory=list)
    catalogue: list[dict[str, Any]] = Field(default_factory=list)
    has_unpublished_changes: bool = False
