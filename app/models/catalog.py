import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    slug: Mapped[str] = mapped_column(String(50), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    subtitle: Mapped[str] = mapped_column(String(160), nullable=False)
    image_key: Mapped[str] = mapped_column(String(100), nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    subcategories: Mapped[list[str] | None] = mapped_column(ARRAY(String(120)), nullable=True)
    #: Cheapest a product in this category may be and still be shown.
    #:
    #: Null means no floor, which is where every category starts. A GH₵1 sachet
    #: is a real price in groceries and an obvious placeholder in furniture, so
    #: the number belongs to whoever runs the category, not to this file.
    #:
    #: Integer to match product prices, which are integer columns throughout.
    min_price: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class Product(Base):
    __tablename__ = "products"

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    #: small | medium | large. Large needs a car or van.
    package_size: Mapped[str] = mapped_column(String(8), nullable=False, default="small", server_default="small")
    audience_slug: Mapped[str | None] = mapped_column(String(50), index=True, nullable=True)
    section: Mapped[str | None] = mapped_column(String(50), index=True, nullable=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str | None] = mapped_column(String(120), nullable=True)
    subcategory: Mapped[str | None] = mapped_column(String(120), nullable=True)
    category_slugs: Mapped[list[str] | None] = mapped_column(ARRAY(String(80)), nullable=True)
    subcategory_slugs: Mapped[list[str] | None] = mapped_column(ARRAY(String(120)), nullable=True)
    price: Mapped[float] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=False)
    old_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    regular_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    sale_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sale_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    discount: Mapped[str | None] = mapped_column(String(50), nullable=True)
    rating: Mapped[float | None] = mapped_column(nullable=True)
    reviews: Mapped[str | None] = mapped_column(String(50), nullable=True)
    image_key: Mapped[str] = mapped_column(String(100), nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    image_urls: Mapped[list[str] | None] = mapped_column(ARRAY(String(500)), nullable=True)
    color_options: Mapped[list[str] | None] = mapped_column(ARRAY(String(80)), nullable=True)
    size_options: Mapped[list[str] | None] = mapped_column(ARRAY(String(40)), nullable=True)
    specifications: Mapped[list[str] | None] = mapped_column(ARRAY(String(255)), nullable=True)
    placement_tags: Mapped[list[str] | None] = mapped_column(ARRAY(String(50)), nullable=True)
    description: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    is_returnable: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    stock: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    # --- Price negotiation ------------------------------------------------
    # Whether a shopper may haggle. Read on every product card, which is why
    # these live here rather than behind a join.
    is_negotiable: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    #: The vendor's private floor. Never named in a public schema, never sent to
    #: a shopper, and used only to judge offers on the server.
    min_acceptable_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    #: Cap on how many units one agreement may cover. Null means stock decides.
    negotiation_max_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Vendor-written conditions shown to shoppers, e.g. "bulk orders only".
    negotiation_note: Mapped[str | None] = mapped_column(String(255), nullable=True)

    status: Mapped[str] = mapped_column(String(30), default="active", server_default="active", nullable=False)
    #: Who hid a hidden product: "vendor" | "admin" (null = legacy, read as
    #: the vendor). A vendor may re-show only what they hid themselves.
    hidden_by: Mapped[str | None] = mapped_column(String(10), nullable=True)
    store_id: Mapped[str | None] = mapped_column(
        String(50),
        ForeignKey("stores.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    vendor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class Market(Base):
    __tablename__ = "markets"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    slug: Mapped[str] = mapped_column(String(50), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    image_key: Mapped[str] = mapped_column(String(100), nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class Store(Base):
    __tablename__ = "stores"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    category: Mapped[str | None] = mapped_column(String(120), nullable=True)
    audience_slugs: Mapped[list[str] | None] = mapped_column(ARRAY(String(50)), nullable=True)
    market_id: Mapped[str | None] = mapped_column(String(50), nullable=True, index=True)
    market_slug: Mapped[str | None] = mapped_column(String(50), index=True, nullable=True)
    image_key: Mapped[str] = mapped_column(String(100), nullable=False)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    rating: Mapped[float | None] = mapped_column(nullable=True)
    address: Mapped[str | None] = mapped_column(String(255), nullable=True)
    latitude: Mapped[float | None] = mapped_column(nullable=True)
    longitude: Mapped[float | None] = mapped_column(nullable=True)
    phone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    instagram_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    facebook_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tiktok_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    twitter_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    whatsapp_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    website_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    city: Mapped[str | None] = mapped_column(String(120), nullable=True)
    region: Mapped[str | None] = mapped_column(String(120), nullable=True)
    distance_km: Mapped[str | None] = mapped_column(String(20), nullable=True)
    travel_minutes: Mapped[str | None] = mapped_column(String(20), nullable=True)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    image_banner_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    image_banner_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(String(30), default="active", server_default="active", nullable=False)
    #: Why a suspended store is closed: "vendor_suspension" (reopens when the
    #: vendor is reinstated) or "admin" (stays closed until an admin reopens
    #: it). NULL when not suspended. BIZ-017.
    suspension_cause: Mapped[str | None] = mapped_column(String(30), nullable=True)
    #: Whether the store phone and email are shown publicly. Off until the
    #: vendor turns it on in store settings (decision D10, UX-023).
    contact_public: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    #: When the vendor last saved their contact details through store
    #: settings. Values copied from the owner's login at approval (before
    #: D10) have none, and stay private even with contact_public on (D19).
    contact_confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    vendor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    is_on_vacation: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )
    vacation_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: When the shop was deleted. The row stays: orders, payouts and reviews point
    #: at it, and a receipt should still name who the shopper bought from.
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    business_hours: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    # --- What this business actually sells ------------------------------
    # A store is the single vendor identity in Odos, so a photographer who
    # also sells prints is one store with both capabilities, not two
    # accounts. Defaults to products only, which is every store that exists
    # today -- enabling services is an explicit act, so no existing shop is
    # silently listed as a service provider.
    #
    # Read by the services marketplace to decide who may publish a listing;
    # see app/services/service_catalog_service.py.
    #: One person does every service here, so one booking takes the time for all
    #: of them. Off for a team, whose services are booked side by side.
    works_alone: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    offerings: Mapped[list[str] | None] = mapped_column(
        ARRAY(String(20)),
        nullable=True,
        server_default="{products}",
    )
    #: Separate from `status`: a shop can be trading while its service-provider
    #: credentials are still being checked.
    #: unverified | pending | changes_requested | verified.
    #:
    #: `changes_requested` is a reviewer asking for something before they can
    #: decide. It is deliberately not a refusal: the application stays open,
    #: `provider_changes_requested` says what is wanted, and resubmitting
    #: returns the store to `pending` rather than starting again.
    provider_verification: Mapped[str] = mapped_column(
        String(20),
        default="unverified",
        server_default="unverified",
        nullable=False,
    )

    #: Whether ODOS has checked that this is a registered business.
    #: unverified | pending | verified.
    #:
    #: Distinct from `provider_verification`, which is about the person behind a
    #: service -- a plumber's credentials. This is about the shop: a business
    #: certificate an admin has looked at. A shop can be a verified business
    #: with an unverified provider, and the reverse.
    verification_status: Mapped[str] = mapped_column(
        String(20),
        default="unverified",
        server_default="unverified",
        nullable=False,
        index=True,
    )
    verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Storage key for the certificate, never a URL. A business certificate
    #: carries a registered name and number, so reading it is an authorised
    #: request rather than anyone who has ever seen the link.
    business_certificate_key: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )
    provider_headline: Mapped[str | None] = mapped_column(String(200), nullable=True)
    provider_bio: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_years_experience: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Free-form credential list, e.g. ["Certified electrician (GhIE)"].
    provider_credentials: Mapped[list[str] | None] = mapped_column(
        ARRAY(String(200)), nullable=True
    )
    #: Towns and neighbourhoods this provider travels to. A shop answers the
    #: same question with a market and an address; a mobile trade cannot.
    provider_service_areas: Mapped[list[str] | None] = mapped_column(
        ARRAY(String(120)), nullable=True
    )
    #: Where the work happens, from `LOCATION_MODES`: provider | customer |
    #: remote | agreed. Set once at the business level so a new listing can
    #: inherit it instead of asking again.
    provider_location_modes: Mapped[list[str] | None] = mapped_column(
        ARRAY(String(20)), nullable=True
    )
    #: Photographs of finished work, carried across from the application.
    #: A provider's equivalent of a shop front.
    provider_portfolio_urls: Mapped[list[str] | None] = mapped_column(
        ARRAY(String(500)), nullable=True
    )
    #: The trades this provider says they work in, as service category ids.
    #:
    #: `vendor_applications.service_category_ids` has always asked this at
    #: intake and had nowhere to put the answer, so a shop that applied for
    #: services arrived with its coverage and credentials but not its trades.
    provider_category_ids: Mapped[list[str] | None] = mapped_column(
        ARRAY(String(100)), nullable=True
    )
    #: Why a service-provider application was turned down, shown to the
    #: vendor so a refusal is something they can act on rather than a status.
    provider_rejection_reason: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )
    #: What a reviewer still needs before they can decide, shown to the
    #: vendor alongside `changes_requested`.
    #:
    #: Separate from `provider_rejection_reason` because the two ask for
    #: different things. A refusal says the application failed; this says it
    #: is still open and names what is missing — a readable certificate, a
    #: portfolio that is not three stock photographs. Collapsing them into one
    #: column would make "we need one more thing" read as "no".
    provider_changes_requested: Mapped[str | None] = mapped_column(
        String(1000), nullable=True
    )
    #: When they applied. Absent on a store switched on before applications
    #: existed, which is how "pending with nothing to read" is told apart
    #: from a real submission waiting in the queue.
    provider_applied_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: When a reviewer last decided anything — approved, refused, or asked for
    #: more. Lets the queue show how long a vendor has been waiting on *us*
    #: rather than only how long since they asked.
    provider_reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- What this shop charges to deliver ------------------------------
    # Null means "use whatever the platform default is", which is how every
    # store starts and how every store that never opens the setting stays.
    # A shop that never touches them keeps pricing exactly as it does today.
    #
    # The shop sets the price because the shop pays the rider. A flat
    # platform-wide fee is a guess made by the one party that isn't buying the
    # fuel -- it overcharges the shop delivering two streets away and
    # underpays the one crossing Accra. See
    # app/services/delivery_service.py::vendor_delivery_pricing.
    delivery_fee_economy: Mapped[float | None] = mapped_column(Float, nullable=True)
    delivery_fee_express: Mapped[float | None] = mapped_column(Float, nullable=True)
    delivery_fee_same_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: Basket value at or above which this shop delivers free. 0 means always
    #: free (and earns the "Free delivery" badge); null falls back to the
    #: platform threshold.
    free_delivery_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: Turned off by a shop that cannot deliver a method at all -- it then
    #: disappears from checkout for carts containing that shop.
    express_delivery_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    same_day_delivery_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )

    # --- Who carries this shop's orders ------------------------------------
    # own    the shop's own riders / its own dispatch (the original flow)
    # odos   ODOS riders carry every order once it is marked ready
    # hybrid the shop's own riders on the ODOS app get first refusal; after
    #        `hybrid_fallback_minutes` unclaimed the offer widens to ODOS riders
    # A CHECK constraint, not a native enum: see app/models/delivery.py.
    delivery_mode: Mapped[str] = mapped_column(
        String(16), default="own", server_default="own", nullable=False
    )
    hybrid_fallback_minutes: Mapped[int] = mapped_column(
        Integer, default=10, server_default="10", nullable=False
    )
    #: First time the shop handed deliveries to ODOS riders. Kept when it
    #: switches back, so "customer since" survives a trial.
    odos_delivery_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class FlashSaleEvent(Base):
    __tablename__ = "flash_sale_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    subtitle: Mapped[str | None] = mapped_column(String(255), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class FlashSaleEventProduct(Base):
    __tablename__ = "flash_sale_event_products"

    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flash_sale_events.id", ondelete="CASCADE"),
        primary_key=True,
    )
    product_id: Mapped[str] = mapped_column(
        String(100),
        ForeignKey("products.id", ondelete="CASCADE"),
        primary_key=True,
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    flash_sale_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    flash_sale_old_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    stock_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    units_sold: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    #: Most flash-priced units one shopper may hold across their open and paid
    #: orders for this event. Copied from the vendor's nomination (BIZ-009).
    max_per_user: Mapped[int | None] = mapped_column(Integer, nullable=True)


class FlashSaleReminder(Base):
    """One shopper asking to be told when a flash sale starts.

    Unique per (event, user): tapping "notify me" twice is one reminder, and
    the scheduler marks `notified_at` so a reminder fires exactly once even
    though the job window overlaps itself run to run.
    """

    __tablename__ = "flash_sale_reminders"
    __table_args__ = (
        UniqueConstraint("event_id", "user_id", name="uq_flash_sale_reminder_event_user"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flash_sale_events.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )


class FlashSaleNomination(Base):
    __tablename__ = "flash_sale_nominations"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("flash_sale_events.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    product_id: Mapped[str] = mapped_column(
        String(100),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    vendor_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    proposed_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    proposed_old_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    stock_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_per_user: Mapped[int | None] = mapped_column(Integer, nullable=True)
    vendor_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    review_notes: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class PromoBanner(Base):
    __tablename__ = "promo_banners"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    subtitle: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cta_label: Mapped[str] = mapped_column(
        String(80),
        default="Browse deals",
        server_default="Browse deals",
        nullable=False,
    )
    cta_link: Mapped[str | None] = mapped_column(String(500), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    accent: Mapped[str | None] = mapped_column(String(20), nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    campaign_tag: Mapped[str | None] = mapped_column(String(50), nullable=True)
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("merchandising_campaigns.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    link_type: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="deals",
        server_default="deals",
    )
    placement: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="home",
        server_default="home",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class MerchandisingCampaign(Base):
    """First-class marketplace marketing campaign (not a checkout voucher)."""

    __tablename__ = "merchandising_campaigns"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    subtitle: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(String(2000), nullable=True)
    banner_image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    thumbnail_image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    icon_key: Mapped[str | None] = mapped_column(String(80), nullable=True)
    theme_color: Mapped[str | None] = mapped_column(String(20), nullable=True)
    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="draft",
        server_default="draft",
        index=True,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    is_featured: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )
    visibility: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="public",
        server_default="public",
    )
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    display_priority: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    max_products: Mapped[int | None] = mapped_column(Integer, nullable=True)
    product_sort: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="manual",
        server_default="manual",
    )
    hide_out_of_stock: Mapped[bool] = mapped_column(
        Boolean,
        default=True,
        server_default="true",
        nullable=False,
    )
    include_entire_marketplace: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )
    allow_vendor_opt_in: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )
    # Last moment a vendor may nominate a product. Null means "until the campaign ends",
    # which is how every campaign created before submission windows existed behaves.
    submission_deadline: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    # Set in the same transaction that fans the invites out, so a retried publish cannot
    # notify the same vendors twice.
    vendors_notified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    vendors_notified_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    # Participation rules. `min_discount_percent` is the floor a proposed price must clear;
    # `requires_proposed_price` decides whether a vendor must name one at all.
    min_discount_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    requires_proposed_price: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )
    eligibility_rules: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    #: Made by an administrator, so no shop it features may read or rewrite it.
    made_by_odos: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class MerchandisingCampaignProduct(Base):
    __tablename__ = "merchandising_campaign_products"

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("merchandising_campaigns.id", ondelete="CASCADE"),
        primary_key=True,
    )
    product_id: Mapped[str] = mapped_column(
        String(100),
        ForeignKey("products.id", ondelete="CASCADE"),
        primary_key=True,
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_pinned: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
    )


class MerchandisingCampaignCategory(Base):
    __tablename__ = "merchandising_campaign_categories"

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("merchandising_campaigns.id", ondelete="CASCADE"),
        primary_key=True,
    )
    category_slug: Mapped[str] = mapped_column(String(80), primary_key=True)


class MerchandisingCampaignStore(Base):
    __tablename__ = "merchandising_campaign_stores"

    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("merchandising_campaigns.id", ondelete="CASCADE"),
        primary_key=True,
    )
    store_id: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("stores.id", ondelete="CASCADE"),
        primary_key=True,
    )


class MerchandisingCampaignOptIn(Base):
    """Vendor-submitted products for open campaigns (admin-approved)."""

    __tablename__ = "merchandising_campaign_opt_ins"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("merchandising_campaigns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[str] = mapped_column(
        String(100),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    vendor_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )
    # What the vendor proposes the product should cost while the campaign runs. Kept here and
    # never written onto `products.price`: the shelf price must not move because a nomination
    # was submitted, only once an admin approves and the campaign is actually running.
    proposed_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    # The shelf price as it stood at submission, so the discount the admin reviews is the
    # discount that was offered even if the vendor reprices afterwards.
    proposed_old_price: Mapped[float | None] = mapped_column(Numeric(12, 2, asdecimal=False), nullable=True)
    vendor_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    review_notes: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reviewed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class StoreSection(Base):
    """A shelf inside one shop, named by that shop.

    Distinct from Category, which is platform-wide and shared: categories answer
    "show me all shoes on ODOS" and only work because every store uses the same
    words. A section answers "what is in this shop", and only works because the
    shop chose the words itself — a bookshop's "Forex" means nothing to a
    fashion store.

    Sections are therefore never used to filter across stores. Letting two shops
    that both have a "Kids" shelf feed the same cross-store filter would quietly
    corrupt search results.
    """

    __tablename__ = "store_sections"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    store_id: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("stores.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title: Mapped[str] = mapped_column(String(80), nullable=False)
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    #: What this shelf is for, in the shop's own words. Shown on the section's
    #: own page, which is otherwise just a grid with a heading.
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cover_image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    # Hidden without deleting, so the products keep their placement and the
    # shelf can come back without re-filing everything.
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    __table_args__ = (
        # One shop cannot have two shelves with the same name; two different
        # shops both can.
        UniqueConstraint("store_id", "slug", name="uq_store_sections_store_slug"),
    )


class StoreSectionProduct(Base):
    """Which products sit on which shelf.

    Many-to-many on purpose: a pair of jeans belongs under "Jeans" and can also
    appear under "Sale" without being moved out of where it lives.
    """

    __tablename__ = "store_section_products"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    section_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("store_sections.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    product_id: Mapped[str] = mapped_column(
        String(100),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sort_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    __table_args__ = (
        # Assigning a product to a shelf it is already on is a no-op, not a
        # duplicate row that would show the item twice on the store page.
        UniqueConstraint(
            "section_id", "product_id", name="uq_store_section_products_section_product"
        ),
    )


class SavedStore(Base):
    """A shop a shopper kept.

    Scoped to the account rather than the browser so a save survives logout and
    follows the shopper to another device. The unique constraint is what makes
    saving idempotent: pressing save twice is the same save, not two rows that
    would list the shop twice.
    """

    __tablename__ = "saved_stores"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    store_id: Mapped[str] = mapped_column(
        String(50),
        ForeignKey("stores.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    __table_args__ = (
        UniqueConstraint("user_id", "store_id", name="uq_saved_stores_user_store"),
    )
