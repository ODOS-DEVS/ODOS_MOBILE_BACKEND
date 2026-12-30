import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.money import OptionalPriceIn, OptionalPriceOut, PriceOut


class CategoryRead(BaseModel):
    id: str
    slug: str
    title: str
    subtitle: str
    image_key: str
    image_url: str | None = None
    subcategories: list[str] | None = None
    sort_order: int

    model_config = ConfigDict(from_attributes=True)


class ProductRead(BaseModel):
    id: str
    audience_slug: str | None
    section: str | None
    placement_tags: list[str] | None = None
    title: str
    category: str | None
    subcategory: str | None = None
    category_slugs: list[str] | None = None
    subcategory_slugs: list[str] | None = None
    price: PriceOut
    old_price: OptionalPriceOut
    discount: str | None
    #: Whether a shopper may haggle. The vendor's floor, their quantity cap and
    #: everything else private about negotiation is deliberately absent — this
    #: boolean and the public note below are the whole of what a shopper sees.
    is_negotiable: bool = False
    negotiation_note: str | None = None
    rating: float | None
    reviews: str | None
    image_key: str
    image_url: str | None
    image_urls: list[str] | None = None
    color_options: list[str] | None = None
    size_options: list[str] | None = None
    specifications: list[str] | None = None
    description: str | None
    stock: int
    status: str
    store_id: str | None
    sort_order: int
    flash_sale_ends_at: datetime | None = None
    flash_sale_event_slug: str | None = None
    flash_sale_event_title: str | None = None
    flash_sale_stock_limit: int | None = None
    flash_sale_units_remaining: int | None = None
    flash_sale_max_per_user: int | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class FlashSaleEventRead(BaseModel):
    id: uuid.UUID
    slug: str
    title: str
    subtitle: str | None = None
    image_url: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime
    sort_order: int
    product_count: int = 0
    seconds_remaining: int = 0

    model_config = ConfigDict(from_attributes=True)


class MarketRead(BaseModel):
    id: str
    slug: str
    title: str
    image_key: str
    image_url: str | None = None
    sort_order: int

    model_config = ConfigDict(from_attributes=True)


class PromoBannerRead(BaseModel):
    id: uuid.UUID
    title: str
    subtitle: str | None = None
    cta_label: str
    cta_link: str | None = None
    image_url: str | None = None
    accent: str | None = None
    sort_order: int
    campaign_tag: str | None = None
    link_type: str | None = None
    placement: str | None = None

    model_config = ConfigDict(from_attributes=True)


class MerchandisingCampaignRead(BaseModel):
    id: uuid.UUID
    slug: str
    title: str
    subtitle: str | None = None
    description: str | None = None
    banner_image_url: str | None = None
    thumbnail_image_url: str | None = None
    icon_key: str | None = None
    theme_color: str | None = None
    is_featured: bool = False
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    display_priority: int = 0
    product_count: int = 0
    seconds_remaining: int = 0

    model_config = ConfigDict(from_attributes=True)


class MerchandisingCampaignDetailRead(MerchandisingCampaignRead):
    products: list[ProductRead] = []
    has_more: bool = False


class DealsHubSectionRead(BaseModel):
    key: str
    title: str
    subtitle: str | None = None
    kind: str
    count: int | None = None
    badge: str | None = None
    slug: str | None = None


class DealsHubRead(BaseModel):
    banners: list[PromoBannerRead]
    flash_events: list[FlashSaleEventRead]
    promotions: list["StoreVoucherRead"]
    deal_products: list[ProductRead]
    campaigns: list[MerchandisingCampaignRead] = []
    sections: list[DealsHubSectionRead]
    campaign_tags: list[dict[str, str]]


class StoreRead(BaseModel):
    id: str
    slug: str
    title: str
    category: str | None
    audience_slugs: list[str] | None = None
    market_id: str | None
    market_slug: str | None
    image_key: str
    image_url: str | None
    image_banner_key: str | None
    image_banner_url: str | None
    rating: float | None
    address: str | None
    latitude: float | None = None
    longitude: float | None = None
    phone: str | None
    instagram_url: str | None = None
    facebook_url: str | None = None
    tiktok_url: str | None = None
    twitter_url: str | None = None
    whatsapp_url: str | None = None
    website_url: str | None = None
    email: str | None
    #: The vendor chose to publish phone/email. When false both are returned
    #: as null: approval used to copy the owner's login email and phone onto
    #: the store, and they were shown to everyone (UX-023, decision D10).
    contact_public: bool = False
    city: str | None
    region: str | None
    distance_km: str | None
    travel_minutes: str | None
    description: str | None
    status: str
    sort_order: int
    is_on_vacation: bool = False
    vacation_message: str | None = None
    business_hours: dict | None = None
    #: "Free delivery" or "Free over GH₵X" — computed from this store's own
    #: delivery pricing, falling back to the platform default. Null when there
    #: is nothing worth shouting about; a shop charging an ordinary fee gets no
    #: badge rather than a badge announcing that it charges money.
    delivery_badge: str | None = None
    #: What this shop charges for standard delivery, after platform fallback.
    #: Surfaced so a store page can say the number rather than only the badge.
    delivery_fee_from: float | None = None
    #: True when the owning vendor's application is approved and not suspended.
    #: Computed from `users.vendor_status`, never stored on the store row, so a
    #: revoked vendor loses the badge immediately rather than leaving a stale
    #: flag behind. Carries no detail about *how* they were verified.
    is_verified: bool = False

    #: Whether ODOS has checked this is a registered business: a person read its
    #: business certificate and accepted it. unverified | pending | verified.
    #:
    #: Not the same question as `is_verified` above, which only says the owning
    #: vendor's application was approved -- true of every shop a shopper can see,
    #: so it distinguishes nothing. This one does. Added alongside rather than
    #: replacing it, because `is_verified` is a shape the live mobile app
    #: renders.
    #:
    #: The certificate itself is deliberately absent. It carries a registered
    #: name and number and is never served through a public API.
    verification_status: str = "unverified"
    verified_at: datetime | None = None

    # --- The public face of a service provider --------------------------
    # A shop is judged on its products; a provider is judged on themselves,
    # and until now a customer deciding whether to let someone into their
    # house could see a name, a town and a star rating. These are the answers
    # the provider gave on their own application, which they gave in order to
    # be shown. Nothing from the verification file is here -- no Ghana Card,
    # no registration number -- and nothing here is new storage.

    #: ["products"], ["services"] or both. Lets a page tell a provider from a
    #: shop without guessing from whether any listings came back.
    offerings: list[str] = Field(default_factory=lambda: ["products"])
    #: unverified | pending | verified. Separate from `is_verified`, which is
    #: about the vendor account; this is about their trade credentials.
    provider_verification: str = "unverified"
    provider_headline: str | None = None
    provider_bio: str | None = None
    provider_years_experience: int | None = None
    provider_credentials: list[str] = Field(default_factory=list)
    provider_service_areas: list[str] = Field(default_factory=list)
    provider_location_modes: list[str] = Field(default_factory=list)
    provider_portfolio_urls: list[str] = Field(default_factory=list)

    #: Read off the row to decide visibility; never sent (D19).
    contact_confirmed_at: datetime | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def _hide_unpublished_contact(self) -> "StoreRead":
        """Phone, email and a WhatsApp number are public only when the vendor
        opted in (D10) *and* saved them in store settings (D19). Values copied
        from the owner's login at approval were never confirmed and stay
        private even with the switch on (UX-023 reopen)."""
        if not (self.contact_public and self.contact_confirmed_at is not None):
            self.phone = None
            self.email = None
            # Approval also copied the applicant's personal WhatsApp number
            # into whatsapp_url. A bare number is a phone number and follows
            # the same rule; a link the vendor set (wa.me/...) stays.
            raw = (self.whatsapp_url or "").strip()
            if raw and all(ch.isdigit() or ch in "+ -()" for ch in raw):
                self.whatsapp_url = None
        return self

    @field_validator(
        "provider_credentials",
        "provider_service_areas",
        "provider_location_modes",
        "provider_portfolio_urls",
        mode="before",
    )
    @classmethod
    def _null_array_is_empty(cls, value: list[str] | None) -> list[str]:
        """A nullable array column reads as None, which is not a list.

        The field default only applies when the attribute is missing. Read off
        an ORM row it is present and null, so without this the response fails
        validation rather than returning the empty list the client expects.
        """
        return value or []

    @field_validator("offerings", mode="before")
    @classmethod
    def _null_offerings_is_products(cls, value: list[str] | None) -> list[str]:
        """Null means a store written before business types existed.

        Not an empty list, which would read as "trades in nothing". Products
        is what every such store was, and what the column's own server default
        says.
        """
        return value or ["products"]

    model_config = ConfigDict(from_attributes=True)


class SearchResultRead(BaseModel):
    """Search result with product details and relevance score."""

    product: ProductRead
    relevance_score: float
    reason: str


class SearchResponseRead(BaseModel):
    """Search response with results list."""

    query: str
    results: list[SearchResultRead]
    total_count: int
    has_more: bool


from app.schemas.voucher import StoreVoucherRead  # noqa: E402

DealsHubRead.model_rebuild()


class StoreSectionRead(BaseModel):
    """A shelf on a store page, with the products currently on it."""

    id: uuid.UUID
    title: str
    slug: str
    description: str | None = None
    cover_image_url: str | None = None
    sort_order: int
    products: list[ProductRead]

    model_config = ConfigDict(from_attributes=True)


class StoreSectionDetailRead(BaseModel):
    """One shelf and the store it belongs to, for the section's own page.

    Carries the store so the page can show whose shelf this is without a second
    round trip, and so a shared section link renders a complete header.
    """

    id: uuid.UUID
    title: str
    slug: str
    description: str | None = None
    cover_image_url: str | None = None
    sort_order: int
    store: StoreRead
    products: list[ProductRead]

    model_config = ConfigDict(from_attributes=True)


class SavedStoreRead(BaseModel):
    store: StoreRead
    saved_at: datetime


class VendorCampaignBriefRead(BaseModel):
    """A campaign as its vendor submission page needs it: identity plus participation rules."""

    id: uuid.UUID
    slug: str
    title: str
    subtitle: str | None = None
    description: str | None = None
    banner_image_url: str | None = None
    thumbnail_image_url: str | None = None
    theme_color: str | None = None
    status: str
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    submission_deadline: datetime | None = None
    #: Effective close: the explicit deadline, or the campaign end when there is none.
    submission_closes_at: datetime | None = None
    accepts_submissions: bool = False
    requires_proposed_price: bool = False
    min_discount_percent: int | None = None
    max_products: int | None = None
    product_count: int = 0

    model_config = ConfigDict(from_attributes=True)


class VendorCampaignSubmissionRead(BaseModel):
    id: uuid.UUID
    campaign_id: uuid.UUID
    product_id: str
    product_title: str
    product_image_url: str | None = None
    #: The product's price today, for comparison against what was proposed.
    current_price: OptionalPriceOut = None
    proposed_price: OptionalPriceOut = None
    proposed_old_price: OptionalPriceOut = None
    discount_percent: int | None = None
    vendor_note: str | None = None
    status: str
    review_notes: str | None = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class VendorCampaignWorkspaceRead(BaseModel):
    campaign: VendorCampaignBriefRead
    submissions: list[VendorCampaignSubmissionRead] = []


class VendorCampaignSubmissionItem(BaseModel):
    product_id: str = Field(min_length=1, max_length=100)
    proposed_price: OptionalPriceIn = None
    vendor_note: str | None = Field(default=None, max_length=255)


class VendorCampaignSubmissionPayload(BaseModel):
    items: list[VendorCampaignSubmissionItem] = Field(min_length=1, max_length=100)


class VendorCampaignSubmissionOutcome(BaseModel):
    product_id: str
    accepted: bool
    #: Machine-readable refusal: duplicate, not_yours, already_submitted, price_required,
    #: price_invalid, discount_too_small. Null when accepted.
    reason: str | None = None
    detail: str | None = None


class VendorCampaignSubmissionResult(BaseModel):
    campaign_slug: str
    submitted: int
    rejected: int
    outcomes: list[VendorCampaignSubmissionOutcome] = []


class CampaignParticipationRead(BaseModel):
    """Admin-facing participation counters for one campaign."""

    campaign_id: uuid.UUID
    campaign_slug: str
    vendors_notified: int = 0
    vendors_notified_at: datetime | None = None
    vendors_submitted: int = 0
    eligible_vendors: int = 0
    products_nominated: int = 0
    products_approved: int = 0
    products_rejected: int = 0
    products_pending: int = 0
