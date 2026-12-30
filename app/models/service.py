"""Services marketplace domain.

Odos sells two different things through one marketplace. A product is bought
and delivered; a service is *performed*, by a person, usually at an agreed
time and often at a particular place. Those differ enough operationally that
forcing a booking through the product order pipeline would corrupt both, so
services get their own listing and booking tables.

What they deliberately do NOT get is their own account system, payment
gateway, notification channel or payout process. A provider is an existing
`Store` with services switched on (`Store.offerings`), money moves through the
existing `PaymentTransaction` + `PlatformLedgerEntry` + `VendorWallet`
infrastructure, and completion credits the same vendor wallet an order does.
See `app/services/service_booking_service.py`.
"""

import uuid
from datetime import date, datetime, time
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.catalog import Store
    from app.models.user import User


# --------------------------------------------------------------------------
# Vocabularies
#
# Kept as module constants rather than database enums: Postgres enum changes
# need a migration, and the marketplace is expected to grow new pricing and
# booking shapes. Validation happens in the service layer against these, and
# CheckConstraints below pin the values the booking engine actually branches
# on.
# --------------------------------------------------------------------------

#: How a listing's price is arrived at. Drives what the customer is shown and
#: which booking flows are legal for the service.
PRICING_MODELS = (
    "fixed",        # one price, bookable immediately
    "starting_at",  # indicative; final price confirmed by the provider
    "hourly",       # price x hours
    "package",      # customer picks one of several packages
    "quote",        # no price until the provider quotes
    "consultation", # free first conversation
)

#: How a booking comes into existence. A service may support exactly one.
BOOKING_TYPES = (
    "instant",       # pick a slot, pay, confirmed
    "request",       # pick a slot, provider accepts or declines
    "quote",         # describe the job, provider quotes, customer accepts
    "consultation",  # talk first, no slot or money up front
)

#: Where the work happens. A service may support several.
LOCATION_MODES = (
    "provider",  # at the provider's premises
    "customer",  # provider travels to the customer
    "remote",    # online
    "agreed",    # somewhere arranged between the two
)

#: When money is taken.
#:
#: There is no deposit option. Odos takes the full amount at booking and
#: holds it in escrow until the customer confirms the work, which gives the
#: customer the protection a deposit was meant to provide without leaving a
#: balance to chase, a provider part-paid for a finished job, or two payment
#: rows to reconcile per booking.
PAYMENT_TIMINGS = (
    "upfront",  # full amount, held by Odos until release
    "free",     # consultations and quote-first services
)

#: Booking lifecycle. Transitions are enforced in
#: `app/services/service_booking_state.py`; this is only the vocabulary.
BOOKING_STATUSES = (
    "pending_provider",  # request sent, awaiting accept/decline
    "pending_payment",   # accepted or instant, awaiting money
    "confirmed",
    "in_progress",
    "completed",
    "cancelled",
    "declined",
    "expired",
    "disputed",
)

#: When a customer would like a by-request job done, when there is no slot to
#: pick. Deliberately coarse: a trade quoting "sometime Tuesday morning" is
#: being honest, and asking them to commit to 09:15 before they have seen the
#: job produces a diary nobody keeps.
PREFERRED_TIME_WINDOWS = (
    "morning",
    "afternoon",
    "evening",
    "any",
)

#: Statuses that occupy the provider's calendar. The overlap constraint is
#: written against exactly this set, so a declined or expired booking frees
#: its slot immediately.
BLOCKING_BOOKING_STATUSES = (
    "pending_payment",
    "confirmed",
    "in_progress",
)


class ServiceCategory(Base):
    """Admin-managed taxonomy, one level of nesting via `parent_id`.

    A table rather than a constant so categories can be added from the admin
    dashboard without shipping code to four applications — the mobile app, the
    website and the admin all read this.
    """

    __tablename__ = "service_categories"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True, index=True, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    subtitle: Mapped[str | None] = mapped_column(String(160), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    icon: Mapped[str | None] = mapped_column(String(60), nullable=True)
    image_key: Mapped[str | None] = mapped_column(String(100), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    parent_id: Mapped[str | None] = mapped_column(
        String(50),
        ForeignKey("service_categories.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    children: Mapped[list["ServiceCategory"]] = relationship(
        back_populates="parent", remote_side=lambda: [ServiceCategory.parent_id]
    )
    parent: Mapped["ServiceCategory | None"] = relationship(
        back_populates="children", remote_side=lambda: [ServiceCategory.id]
    )


class Service(Base):
    """One bookable offering belonging to a store."""

    __tablename__ = "services"
    __table_args__ = (
        CheckConstraint(
            "pricing_model IN ('fixed','starting_at','hourly','package','quote','consultation')",
            name="ck_services_pricing_model",
        ),
        CheckConstraint(
            "booking_type IN ('instant','request','quote','consultation')",
            name="ck_services_booking_type",
        ),
        CheckConstraint(
            "payment_timing IN ('upfront','free')",
            name="ck_services_payment_timing",
        ),
        CheckConstraint("base_price >= 0", name="ck_services_base_price_non_negative"),
        CheckConstraint(
            "deposit_percent IS NULL OR (deposit_percent > 0 AND deposit_percent <= 100)",
            name="ck_services_deposit_percent_range",
        ),
        CheckConstraint(
            "duration_minutes IS NULL OR duration_minutes > 0",
            name="ck_services_duration_positive",
        ),
        Index("ix_services_store_status", "store_id", "status"),
        Index("ix_services_category_status", "category_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    slug: Mapped[str] = mapped_column(String(140), unique=True, index=True, nullable=False)
    store_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Denormalised from the store so provider-scoped queries and permission
    #: checks do not need a join on every request, mirroring
    #: `OrderItem.vendor_user_id`.
    vendor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    category_id: Mapped[str | None] = mapped_column(
        String(50), ForeignKey("service_categories.id", ondelete="SET NULL"), nullable=True, index=True
    )
    subcategory_id: Mapped[str | None] = mapped_column(
        String(50), ForeignKey("service_categories.id", ondelete="SET NULL"), nullable=True, index=True
    )

    title: Mapped[str] = mapped_column(String(255), nullable=False)
    summary: Mapped[str | None] = mapped_column(String(300), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    pricing_model: Mapped[str] = mapped_column(String(20), nullable=False, default="fixed")
    booking_type: Mapped[str] = mapped_column(String(20), nullable=False, default="request")
    #: "upfront" is the escrow model: the customer pays in full and Odos holds it. The default
    #: was left at "on_completion" when escrow dropped deposits, which both this column's own
    #: check constraint and ServiceWrite's validator reject -- so any service created without an
    #: explicit payment_timing failed.
    payment_timing: Mapped[str] = mapped_column(String(20), nullable=False, default="upfront")

    #: Float with `round_money`, matching `Order.total_amount` and the ledger.
    #: Products store integer prices, but an hourly rate of 37.50 and a 30%
    #: deposit both need the decimal, and the financial layer this feeds is
    #: float throughout.
    base_price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="GHS", server_default="GHS")
    #: Legacy. Deposits were removed when escrow landed; no permitted payment_timing uses it.
    deposit_percent: Mapped[float | None] = mapped_column(Float, nullable=True)

    #: How long one appointment occupies the calendar. Null for services with
    #: no slot (quote and consultation flows).
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Cleanup/travel gap enforced after each appointment.
    buffer_minutes: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    location_modes: Mapped[list[str] | None] = mapped_column(ARRAY(String(20)), nullable=True)
    #: Free-text coverage for providers who travel, e.g. ["Accra", "Tema"].
    service_areas: Mapped[list[str] | None] = mapped_column(ARRAY(String(120)), nullable=True)

    #: Hours before the start time that booking closes.
    lead_time_hours: Mapped[int] = mapped_column(Integer, default=2, server_default="2", nullable=False)
    #: How far ahead the calendar is open.
    max_advance_days: Mapped[int] = mapped_column(Integer, default=60, server_default="60", nullable=False)

    requirements_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancellation_policy: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The terms a refund follows (D23). Free to cancel up to this many hours
    #: before the start; after that the provider keeps cancellation_fee_percent
    #: of the payment. Both null means no policy: a full refund.
    cancellation_free_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cancellation_fee_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: draft | pending_review | active | paused | rejected | archived.
    #: Only 'active' is publicly bookable; enforced in the booking service.
    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="draft", server_default="draft", index=True
    )
    rejection_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    review_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    #: Never maintained. No write path increments this, so it is 0 on every
    #: listing in the database -- the admin table counts live instead (see
    #: `list_services_for_admin`). It still appears in the public popularity
    #: sort, where being uniformly zero makes it a no-op tiebreaker rather
    #: than a wrong answer. Count from `bookings` rather than trusting it.
    booking_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    store: Mapped["Store"] = relationship()
    images: Mapped[list["ServiceImage"]] = relationship(
        back_populates="service", cascade="all, delete-orphan", order_by="ServiceImage.sort_order"
    )

    @property
    def from_price(self) -> float | None:
        """The lowest price a customer can actually pay for this listing.

        The cheapest *active* package wherever a menu exists, and the base
        price otherwise. The two were never reconciled: a listing marked
        `starting_at` advertised its `base_price` even when every package it
        sold cost more, so PGL offered "From GH₵1,000" above a menu beginning
        at GH₵1,500 -- a price with nothing behind it.

        A menu wins regardless of `pricing_model`, which is the same rule the
        booking panel applies when it insists a package is chosen.
        """
        prices = [
            package.price
            for package in (self.packages or [])
            if package.is_active and package.price is not None
        ]
        if prices:
            return round(min(prices), 2)
        if self.pricing_model in ("quote", "consultation"):
            return None
        return round(self.base_price or 0.0, 2)

    @property
    def image_url(self) -> str | None:
        """The one picture that represents this listing.

        `ServiceSummaryRead.image_url` has always declared this field and the
        model never had it, so it serialised as null on every card: listings
        with a full gallery still rendered as a grey placeholder.

        Portfolio frames are skipped. They are past work rather than what is
        being sold, so leading a card with one would advertise a job the
        customer cannot buy -- unless there is nothing else, in which case a
        real photograph still beats a placeholder.
        """
        gallery = self.images or []
        for image in gallery:
            if not image.is_portfolio and image.image_url:
                return image.image_url
        return next((image.image_url for image in gallery if image.image_url), None)
    packages: Mapped[list["ServicePackage"]] = relationship(
        back_populates="service", cascade="all, delete-orphan", order_by="ServicePackage.sort_order"
    )
    addons: Mapped[list["ServiceAddon"]] = relationship(
        back_populates="service", cascade="all, delete-orphan", order_by="ServiceAddon.sort_order"
    )
    availability_rules: Mapped[list["ServiceAvailabilityRule"]] = relationship(
        back_populates="service", cascade="all, delete-orphan"
    )

    @property
    def provider_name(self) -> str | None:
        """Who is doing the work.

        A discovery card has to answer "who am I hiring" and the summary shape
        carried `store_id` alone, which is an identifier rather than an answer.
        The store is already joined by `_public_services_stmt`, so this costs
        nothing extra to serialise.
        """
        return self.store.title if self.store else None

    @property
    def provider_verification(self) -> str | None:
        return self.store.provider_verification if self.store else None

    @property
    def provider_city(self) -> str | None:
        return self.store.city if self.store else None

    @property
    def provider(self):
        """The provider block the detail response carries.

        A plain object rather than the Store row: the listing exposes only
        what a shopper needs to decide who they are hiring, and none of the
        delivery, market or commercial fields a store also holds.
        """
        store = self.store
        if store is None:
            return None
        return {
            "store_id": store.id,
            "slug": store.slug,
            "name": store.title,
            "city": store.city,
            "verification": store.provider_verification,
            "headline": store.provider_headline,
            "years_experience": store.provider_years_experience,
            "rating": store.rating,
            "logo_url": store.image_url,
            "cover_url": store.image_banner_url,
            "bio": store.provider_bio,
            "credentials": list(store.provider_credentials or []),
            "service_areas": list(store.provider_service_areas or []),
            "member_since": store.created_at.date() if store.created_at else None,
            # Counted by the detail read (get_public_service_detail); absent elsewhere.
            **getattr(self, "_provider_stats", {}),
        }

    @property
    def projects(self):
        """Published past work for this listing, set by get_public_service.

        Not a relationship: projects belong to the store and only optionally
        to one listing, so the controller chooses which to show and in what
        order.
        """
        return getattr(self, "_public_projects", [])


class ProviderTeamMember(Base):
    """A person who does the work for a provider.

    A one-person trade never touches this. It exists for the salon with four
    stylists and the cleaning firm with a crew: the diary is meaningless if
    every booking belongs to "the business" and nobody can tell who is
    actually going.

    Deliberately not a user account. Most staff in these businesses do not
    have an ODOS login and do not want one, and requiring a sign-up before a
    provider can write down who works for them would mean the feature goes
    unused. `user_id` is there for the ones who later do.
    """

    __tablename__ = "provider_team_members"
    __table_args__ = (
        Index("ix_provider_team_members_store_active", "store_id", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    store_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Set only when this person also has an ODOS account. Nullable and
    #: ON DELETE SET NULL: deleting a user must not erase the business's
    #: record of who did the work.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    full_name: Mapped[str] = mapped_column(String(160), nullable=False)
    #: What they do, in the provider's words -- "Senior stylist", "Apprentice".
    role_title: Mapped[str | None] = mapped_column(String(120), nullable=True)
    phone_number: Mapped[str | None] = mapped_column(String(30), nullable=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: Free-form, same reasoning as provider credentials: Ghana's trades are
    #: not uniformly certified and a fixed list would exclude most answers.
    specialties: Mapped[list[str] | None] = mapped_column(ARRAY(String(120)), nullable=True)
    #: Whether this person is shown on the public profile. Off by default:
    #: naming an employee publicly is the provider's decision to make, not a
    #: side effect of adding them to a rota.
    is_public: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    #: Soft state rather than deletion, so bookings already assigned to
    #: someone who has left still say who did the work.
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    store: Mapped["Store"] = relationship()


class ServiceImage(Base):
    """Gallery and portfolio frames for a listing."""

    __tablename__ = "service_images"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("services.id", ondelete="CASCADE"), nullable=False, index=True
    )
    image_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    image_url: Mapped[str | None] = mapped_column(String(600), nullable=True)
    caption: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Portfolio frames are past work rather than what is being sold, so the
    #: listing gallery and the portfolio strip can be rendered separately.
    is_portfolio: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    service: Mapped["Service"] = relationship(back_populates="images")


class ProviderProject(Base):
    """One piece of past work a provider shows off: a job, with its story.

    A portfolio used to be loose photographs (`ServiceImage.is_portfolio`,
    `Store.provider_portfolio_urls`) with at most a caption. A customer
    deciding whether to let someone retile their bathroom wants the job: what
    it was, where, how long it took, and the room before and after. Belongs to
    the provider's store, and optionally to the listing it shows off, so one
    project can appear on every listing it is relevant to.
    """

    __tablename__ = "provider_projects"
    __table_args__ = (Index("ix_provider_projects_store_published", "store_id", "is_published"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    store_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    service_id: Mapped[str | None] = mapped_column(
        String(100), ForeignKey("services.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    summary: Mapped[str | None] = mapped_column(String(300), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    location: Mapped[str | None] = mapped_column(String(160), nullable=True)
    completed_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: Free text on purpose: "3 days", "two weekends", "6 weeks with a crew of four".
    duration_label: Mapped[str | None] = mapped_column(String(80), nullable=True)
    tags: Mapped[list[str] | None] = mapped_column(ARRAY(String(40)), nullable=True)
    is_published: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    images: Mapped[list["ProviderProjectImage"]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        order_by="ProviderProjectImage.sort_order",
    )

    @property
    def cover_url(self) -> str | None:
        """The frame a card leads with: the finished result if there is one."""
        frames = self.images or []
        for kind in ("after", "gallery", "before"):
            for image in frames:
                if image.kind == kind and image.image_url:
                    return image.image_url
        return None


class ProviderProjectImage(Base):
    """A photograph of a project. `before` and `after` frames pair by order."""

    __tablename__ = "provider_project_images"
    __table_args__ = (
        CheckConstraint("kind IN ('gallery', 'before', 'after')", name="ck_provider_project_images_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("provider_projects.id", ondelete="CASCADE"), nullable=False, index=True
    )
    image_url: Mapped[str] = mapped_column(String(600), nullable=False)
    caption: Mapped[str | None] = mapped_column(String(255), nullable=True)
    kind: Mapped[str] = mapped_column(String(10), nullable=False, default="gallery", server_default="gallery")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    project: Mapped["ProviderProject"] = relationship(back_populates="images")


class ServicePackage(Base):
    """A named tier of a service — Basic / Standard / Premium and the like."""

    __tablename__ = "service_packages"
    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_service_packages_price_non_negative"),
        UniqueConstraint("service_id", "slug", name="uq_service_packages_service_slug"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("services.id", ondelete="CASCADE"), nullable=False, index=True
    )
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(140), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Plain list of what the buyer gets, e.g. ["80 edited photos", "2 hours"].
    #: Deliberately unstructured: every trade describes its deliverables
    #: differently, and a fixed column set would fit photography and fail
    #: plumbing.
    inclusions: Mapped[list[str] | None] = mapped_column(ARRAY(String(200)), nullable=True)
    #: Smallest order this package is sold in: fifty plates, ten shirts.
    #: 1 means "one of this", which is what every package meant before
    #: caterers and printers needed a floor.
    min_quantity: Mapped[int] = mapped_column(
        Integer, default=1, server_default="1", nullable=False
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    service: Mapped["Service"] = relationship(back_populates="packages")


class ServiceAddon(Base):
    """An optional extra a customer can attach to a booking."""

    __tablename__ = "service_addons"
    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_service_addons_price_non_negative"),
        CheckConstraint("max_quantity >= 1", name="ck_service_addons_max_quantity"),
        UniqueConstraint("service_id", "slug", name="uq_service_addons_service_slug"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("services.id", ondelete="CASCADE"), nullable=False, index=True
    )
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(140), nullable=False)
    description: Mapped[str | None] = mapped_column(String(400), nullable=True)
    price: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    #: Extras that lengthen the appointment push the end time out, which the
    #: overlap check then honours — an extra hour of shooting must not let the
    #: next customer book over it.
    duration_minutes: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    max_quantity: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    service: Mapped["Service"] = relationship(back_populates="addons")


class ServiceAvailabilityRule(Base):
    """A recurring weekly window during which a service can be booked."""

    __tablename__ = "service_availability_rules"
    __table_args__ = (
        CheckConstraint("weekday BETWEEN 0 AND 6", name="ck_availability_weekday_range"),
        CheckConstraint("end_time > start_time", name="ck_availability_time_order"),
        Index("ix_availability_service_weekday", "service_id", "weekday"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    service_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("services.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: 0 = Monday, matching `datetime.weekday()`.
    weekday: Mapped[int] = mapped_column(Integer, nullable=False)
    start_time: Mapped[time] = mapped_column(Time, nullable=False)
    end_time: Mapped[time] = mapped_column(Time, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="true", nullable=False
    )

    service: Mapped["Service"] = relationship(back_populates="availability_rules")


class ServiceAvailabilityException(Base):
    """A specific date that overrides the weekly rules.

    Scoped to the store rather than one service: a provider closing for a
    public holiday means every service they run is shut that day, and making
    them repeat the date per listing invites the one they forget.
    """

    __tablename__ = "service_availability_exceptions"
    __table_args__ = (
        UniqueConstraint(
            "store_id", "service_id", "exception_date", name="uq_availability_exception_day"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    store_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Null applies the exception to every service the store runs.
    service_id: Mapped[str | None] = mapped_column(
        String(100), ForeignKey("services.id", ondelete="CASCADE"), nullable=True, index=True
    )
    exception_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    #: False closes the day outright; True opens it with the times below,
    #: which is how a provider offers a one-off Sunday.
    is_available: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    start_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    end_time: Mapped[time | None] = mapped_column(Time, nullable=True)
    note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class Booking(Base):
    """A customer's engagement of a service.

    Deliberately not an `Order`. An order is a basket of goods that ships;
    a booking is one provider's time, which can be requested before it is
    priced, quoted before it is agreed, and paid in two parts. Reusing
    `orders` would have meant nullable delivery columns, a second meaning for
    order status, and a 1:1 payment row that cannot express a deposit.

    Money still flows through the existing rails: `PaymentTransaction` rows
    point here via `booking_id`, and completion credits the same
    `VendorWallet` an order does.
    """

    __tablename__ = "bookings"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending_provider','pending_payment','confirmed','in_progress',"
            "'completed','cancelled','declined','expired','disputed')",
            name="ck_bookings_status",
        ),
        CheckConstraint("total_amount >= 0", name="ck_bookings_total_non_negative"),
        CheckConstraint("amount_paid >= 0", name="ck_bookings_paid_non_negative"),
        CheckConstraint(
            "scheduled_end_at IS NULL OR scheduled_start_at IS NULL "
            "OR scheduled_end_at > scheduled_start_at",
            name="ck_bookings_schedule_order",
        ),
        CheckConstraint(
            "preferred_time_window IS NULL OR preferred_time_window IN "
            "('morning','afternoon','evening','any')",
            name="ck_bookings_preferred_time_window",
        ),
        Index(
            "uq_bookings_customer_idempotency",
            "customer_user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        #: One open request per customer, per service, per start time.
        #:
        #: `ix_bookings_no_overlap` deliberately lets two *different* customers
        #: ask for the same time and leaves the choice to the provider. It says
        #: nothing about one customer asking repeatedly: eight identical POSTs
        #: for the same 14:00 slot all returned 201, and each one sent the
        #: provider its own "new booking request" push. An unaccepted request
        #: costs the sender nothing, so there was no ceiling on that.
        #:
        #: Scoped to `pending_provider` only. Accepting moves the row to
        #: `pending_payment` and out of this index, so the transition can never
        #: collide with a request the same customer still has open.
        Index(
            "uq_bookings_one_open_request",
            "service_id",
            "customer_user_id",
            "scheduled_start_at",
            unique=True,
            postgresql_where=text(
                "scheduled_start_at IS NOT NULL AND status = 'pending_provider'"
            ),
        ),
        Index("ix_bookings_customer_status", "customer_user_id", "status"),
        Index("ix_bookings_store_status", "store_id", "status"),
        Index("ix_bookings_service_start", "service_id", "scheduled_start_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    #: Human reference, same shape of idea as `Order.order_number`.
    booking_number: Mapped[str] = mapped_column(String(30), unique=True, index=True, nullable=False)

    service_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("services.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    store_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    #: RESTRICT, not CASCADE: a completed booking is a financial record. A
    #: listing being deleted must not take the money trail with it.
    provider_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    customer_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    package_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("service_packages.id", ondelete="SET NULL"), nullable=True
    )

    status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="pending_provider", index=True
    )
    booking_type: Mapped[str] = mapped_column(String(20), nullable=False)

    scheduled_start_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    #: Start + duration + add-on time + buffer. Stored rather than derived so
    #: the overlap constraint has a column to range over, and so a later
    #: change to the listing's duration cannot retroactively move a booking
    #: that was already agreed.
    scheduled_end_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    timezone_name: Mapped[str] = mapped_column(
        String(60), nullable=False, default="Africa/Accra", server_default="Africa/Accra"
    )

    #: What the customer asked for when there was no slot to pick.
    #:
    #: A by-request service has no appointment length, so the calendar cannot
    #: offer times and `scheduled_start_at` stays null until the provider
    #: agrees one. Without these two the customer's answer to "when?" was
    #: thrown away: the vendor's queue showed "No time scheduled yet" on a
    #: booking the customer had in fact dated, and had to ask again in chat.
    preferred_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: morning | afternoon | evening | any
    preferred_time_window: Mapped[str | None] = mapped_column(String(20), nullable=True)

    location_mode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    location_address: Mapped[str | None] = mapped_column(String(500), nullable=True)
    location_city: Mapped[str | None] = mapped_column(String(120), nullable=True)
    location_region: Mapped[str | None] = mapped_column(String(120), nullable=True)
    location_latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    location_longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    customer_note: Mapped[str | None] = mapped_column(Text, nullable=True)

    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="GHS", server_default="GHS")
    #: Every figure below is computed server-side from the listing at the
    #: moment of booking. Nothing here is accepted from the client.
    base_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    addons_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    total_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    deposit_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    amount_paid: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    #: Snapshot of the platform cut at agreement time. Keeping it on the row
    #: means a later change to the global rate cannot silently restate what a
    #: provider was promised for work already done.
    commission_rate: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    commission_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    provider_net_amount: Mapped[float] = mapped_column(Float, nullable=False, default=0.0, server_default="0")
    #: unpaid | deposit_paid | paid | refunded | partially_refunded |
    #: non_refundable (cancelled under terms that keep the whole payment, D25)
    payment_status: Mapped[str] = mapped_column(
        String(30), nullable=False, default="unpaid", server_default="unpaid", index=True
    )
    #: The service's cancellation terms when this booking was made (D25). The
    #: refund follows these, never the listing's current terms. Null = none.
    cancellation_free_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cancellation_fee_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)

    #: Line-item breakdown of chosen add-ons, frozen at booking time.
    pricing_breakdown: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    #: Holds a slot while the customer completes payment. Past this the
    #: sweeper expires the booking and the slot returns to the calendar —
    #: opening the booking screen must not reserve a slot forever.
    payment_deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_by: Mapped[str | None] = mapped_column(String(20), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # --- Escrow -------------------------------------------------------
    # Odos holds the money from payment until the work is confirmed. The
    # provider marking a booking complete is a claim, not a release; the
    # customer confirming it, or the grace window elapsing, is what pays.
    # Mirrors how `OrderPackage.auto_release_at` settles a delivery.
    #
    #: Provider says the work is done. Starts the grace window.
    work_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Customer agrees it is done. Releases immediately.
    customer_confirmed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: When the hold lapses on its own if the customer never responds.
    #: Without this a silent customer would strand a provider's money.
    auto_release_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Set when the provider's wallet is credited, so a retried release,
    #: a replayed webhook or the sweeper racing a confirmation cannot pay twice.
    earnings_released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: customer_confirmed | auto_released | admin_released -- why it paid out.
    earnings_release_reason: Mapped[str | None] = mapped_column(String(30), nullable=True)

    #: One click, one booking.
    #:
    #: The client sends a key it generated for this attempt; a repeat of the
    #: same key returns the booking already made rather than making a second.
    #: A disabled button is not enough on its own -- a double tap, a flaky
    #: connection retried by the browser, or a customer refreshing the payment
    #: page all arrive as two identical requests, and the slot constraint only
    #: catches the subset that collide on time.
    #:
    #: Scoped per customer by `uq_bookings_customer_idempotency`: keys are
    #: client-generated, so one customer's key must never match another's row.
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    service: Mapped["Service"] = relationship()
    store: Mapped["Store"] = relationship()
    #: selectin: the name is serialised on every row of the provider's queue,
    #: and a lazy load here is one query per booking.
    customer: Mapped["User"] = relationship(
        foreign_keys=[customer_user_id], lazy="selectin"
    )
    addons: Mapped[list["BookingAddon"]] = relationship(
        back_populates="booking", cascade="all, delete-orphan"
    )
    #: Who is actually going. Null means the provider has not said, which is
    #: every booking for a one-person trade and the normal state for a new one.
    #: ON DELETE SET NULL via the FK: removing a team member must not remove
    #: the booking.
    assigned_member_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("provider_team_members.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    assigned_member: Mapped["ProviderTeamMember | None"] = relationship(
        lazy="selectin", viewonly=True
    )

    status_history: Mapped[list["BookingStatusEvent"]] = relationship(
        back_populates="booking",
        cascade="all, delete-orphan",
        order_by="BookingStatusEvent.created_at",
    )
    #: Complaints raised against this booking, oldest first. Usually empty,
    #: and usually at most one -- see `uq_booking_disputes_one_open` for why
    #: it is a list rather than a single row.
    disputes: Mapped[list["BookingDispute"]] = relationship(
        back_populates="booking",
        cascade="all, delete-orphan",
        order_by="BookingDispute.created_at",
    )
    #: At most one, enforced by uq_service_reviews_booking. Eagerly loaded
    #: because every booking list renders whether a review is still owed, and
    #: a lazy load here is one query per row.
    review: Mapped["ServiceReview | None"] = relationship(
        lazy="selectin", viewonly=True
    )

    #: The tier bought. Viewonly and selectin: `BookingRead` serialises its
    #: title on every row, and a lazy load here is one query per booking on
    #: every list page.
    package: Mapped["ServicePackage | None"] = relationship(
        lazy="selectin", viewonly=True
    )



    @property
    def package_title(self) -> str | None:
        """What the customer actually bought, in the provider's words.

        Read from the live package rather than copied onto the booking. A
        renamed tier should read correctly in the customer's history; the
        *price* is what must never move, and that is already frozen on the
        row.
        """
        return self.package.title if self.package is not None else None

    @property
    def service_title(self) -> str | None:
        return self.service.title if self.service is not None else None

    @property
    def provider_name(self) -> str | None:
        """Who is doing the work.

        The customer's list had only `service_title`, so every sentence that
        needed a person used the listing instead: "Maths and science tutoring
        (JHS/SHS) accepted -- pay within 10 minutes". A listing cannot accept
        anything. Read from the store rather than copied, like the titles
        above.
        """
        return self.store.title if self.store is not None else None

    @property
    def customer_name(self) -> str | None:
        """Who the job is for.

        The provider's queue listed "Booking BKG-123456" and nothing else, so
        six bookings were indistinguishable without opening each. Shown to the
        provider doing the work and to the customer themselves; it carries no
        contact details, which stay behind the chat thread.
        """
        return getattr(self.customer, "full_name", None)

    @property
    def quotation_reference(self) -> str | None:
        """The enquiry this booking came from, if it came from one.

        Read out of `pricing_breakdown`, where `accept_quotation` has always
        written it, rather than given a column: the link is already recorded
        and a second copy is a second thing to keep true. Reading it back this
        way also means bookings made before this was surfaced have it too.
        """
        breakdown = self.pricing_breakdown or {}
        if breakdown.get("source") != "quotation":
            return None
        reference = breakdown.get("quotation_reference")
        return str(reference) if reference else None

    @property
    def is_self_booking(self) -> bool:
        """Whether the customer and the provider are the same person.

        Refused at creation now, but rows made before that exist and cannot be
        acted on by anybody: the actor resolution matches the customer first,
        so the vendor's own Accept is refused as a customer action. Clients
        use this to say so plainly instead of offering buttons that error.
        """
        return (
            self.provider_user_id is not None
            and self.customer_user_id == self.provider_user_id
        )

    @property
    def payment_timing(self) -> str:
        """How this service is paid for, carried onto the booking.

        The vendor's queue needs it to know whether accepting outright would
        hold a slot against no money -- the move the server now refuses. Read
        from the listing rather than frozen on the row: it only decides which
        button to offer, and the server has the final say either way.
        """
        return getattr(self.service, "payment_timing", "upfront") or "upfront"

    @property
    def has_review(self) -> bool:
        """Whether the customer has already left their one review.

        Read by BookingRead so a client can stop offering a review the API
        would refuse. A property rather than a column because the reviews
        table is the fact; a duplicate flag would be a second thing to keep
        true.
        """
        return self.review is not None

    @property
    def awaiting_confirmation(self) -> bool:
        """The work is done and ODOS still holds what was paid for it."""
        return self.status == "completed" and self.earnings_released_at is None and self.amount_paid > 0


class BookingAddon(Base):
    """An add-on as purchased, priced at the time of booking."""

    __tablename__ = "booking_addons"
    __table_args__ = (
        CheckConstraint("quantity >= 1", name="ck_booking_addons_quantity"),
        CheckConstraint("unit_price >= 0", name="ck_booking_addons_price"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: SET NULL, with the title copied below: deleting an add-on from a
    #: listing must not rewrite what a past customer was charged for.
    addon_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("service_addons.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(140), nullable=False)
    unit_price: Mapped[float] = mapped_column(Float, nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    duration_minutes: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    line_total: Mapped[float] = mapped_column(Float, nullable=False)

    booking: Mapped["Booking"] = relationship(back_populates="addons")


class BookingStatusEvent(Base):
    """Audit trail of lifecycle changes, mirroring `OrderStatusEvent`."""

    __tablename__ = "booking_status_events"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    from_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    to_status: Mapped[str] = mapped_column(String(30), nullable=False)
    #: customer | provider | admin | system — who caused it, which matters in
    #: a dispute and decides which cancellation policy applies.
    actor_role: Mapped[str] = mapped_column(String(20), nullable=False)
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    metadata_json: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, index=True
    )

    booking: Mapped["Booking"] = relationship(back_populates="status_history")


class ServiceQuotation(Base):
    """A provider's priced answer to a described job."""

    __tablename__ = "service_quotations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('requested','sent','accepted','declined','expired','withdrawn')",
            name="ck_quotations_status",
        ),
        CheckConstraint(
            "quoted_amount IS NULL OR quoted_amount >= 0", name="ck_quotations_amount"
        ),
        CheckConstraint(
            "budget_amount IS NULL OR budget_amount >= 0", name="ck_quotations_budget"
        ),
        Index("ix_quotations_store_status", "store_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    reference: Mapped[str] = mapped_column(String(30), unique=True, index=True, nullable=False)
    service_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("services.id", ondelete="CASCADE"), nullable=False, index=True
    )
    store_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    customer_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="requested", server_default="requested", index=True
    )

    customer_brief: Mapped[str] = mapped_column(Text, nullable=False)
    preferred_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    location_mode: Mapped[str | None] = mapped_column(String(20), nullable=True)
    location_city: Mapped[str | None] = mapped_column(String(120), nullable=True)
    #: What the customer has to spend, if they chose to say.
    #:
    #: Optional and deliberately unenforced -- it does not cap the quote. A
    #: provider who knows the budget can propose the job that fits it instead
    #: of guessing high and losing the work, or say early that it cannot be
    #: done for that, which saves both sides a week.
    budget_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: The package the customer started from, when they picked one before
    #: asking. SET NULL rather than CASCADE: a provider retiring a tier must
    #: not delete the enquiry that referenced it.
    package_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("service_packages.id", ondelete="SET NULL"),
        nullable=True,
    )

    quoted_amount: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False, default="GHS", server_default="GHS")
    provider_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    estimated_duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: A quote is an offer with a shelf life; past this it cannot be accepted.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    #: Set once the customer accepts and a booking is raised from the quote.
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


    #: Eagerly loaded: the provider's enquiry queue shows who is asking and
    #: which tier they started from on every row, and a lazy load here is two
    #: queries per enquiry on a page that lists two hundred.
    customer: Mapped["User"] = relationship(lazy="selectin", viewonly=True)
    package: Mapped["ServicePackage | None"] = relationship(
        lazy="selectin", viewonly=True
    )

    service: Mapped["Service"] = relationship(lazy="selectin", viewonly=True)

    @property
    def service_title(self) -> str | None:
        """What the price is for. The public listing can't answer that while it is paused or in review."""
        return self.service.title if self.service is not None else None

    @property
    def customer_name(self) -> str | None:
        """Who is asking.

        The queue showed a brief with no name attached, so a provider
        answering three enquiries could not tell which conversation was
        which.
        """
        return getattr(self.customer, "full_name", None)

    @property
    def package_title(self) -> str | None:
        return self.package.title if self.package is not None else None

    #: Every bid, oldest first. Superseded ones included -- see the offer
    #: model for why the losing numbers are kept.
    offers: Mapped[list["ServiceQuotationOffer"]] = relationship(
        back_populates="quotation",
        cascade="all, delete-orphan",
        order_by="ServiceQuotationOffer.created_at",
    )
    #: Photographs and documents from either side, oldest first.
    attachments: Mapped[list["ServiceQuotationAttachment"]] = relationship(
        back_populates="quotation",
        cascade="all, delete-orphan",
        order_by="ServiceQuotationAttachment.created_at",
    )


class ServiceQuotationOffer(Base):
    """One bid in a quotation's back-and-forth.

    Services used to hold a single price: the provider named it, the customer
    took it or left it. Work is not bought that way here -- "three bedrooms
    needs two coats and I supply the paint" gets answered with "I'll buy the
    paint myself", and the price that ends the conversation is rarely the one
    that opened it.

    Same shape and vocabulary as `negotiation_offers` on the product side, so
    a customer haggling over a sofa and over a paint job meets one idea of
    what an offer is.

    Superseded rows are kept rather than deleted. The movement between numbers
    is what makes a final price feel settled instead of imposed, and a thread
    that shows only the last offer reads as a demand.
    """

    __tablename__ = "service_quotation_offers"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    quotation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("service_quotations.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Null once an account is deleted; `actor_role` still says which side
    #: this came from, so the history stays readable.
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: customer | provider
    actor_role: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="GHS", nullable=False)
    #: Why this number. Scope is what the argument is actually about.
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    estimated_duration_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: pending | accepted | rejected | withdrawn | superseded
    status: Mapped[str] = mapped_column(String(20), default="pending", nullable=False)
    responded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    quotation: Mapped["ServiceQuotation"] = relationship(back_populates="offers")


class ServiceQuotationAttachment(Base):
    """A file hung off a quotation thread — usually a photograph of the job.

    A written brief does not describe work. "Paint my living room" and a
    picture of the living room are not the same request, and a provider
    pricing the first is guessing. The same is true in the other direction:
    a sketch or a materials list answers a question that paragraphs cannot.

    Either side may attach, which is what `actor_role` records. Files go
    through the chat attachment pipeline rather than the listing-image one,
    because a brief carries receipts and measurements as often as photographs
    and that path already validates documents by magic bytes.
    """

    __tablename__ = "service_quotation_attachments"
    __table_args__ = (
        CheckConstraint(
            "actor_role IN ('customer','provider')",
            name="ck_quotation_attachments_actor_role",
        ),
        CheckConstraint(
            "file_kind IN ('image','file')",
            name="ck_quotation_attachments_file_kind",
        ),
        Index("ix_quotation_attachments_quotation", "quotation_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    quotation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("service_quotations.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Null once an account is deleted; `actor_role` still says which side
    #: sent it, so a thread read during a dispute stays attributable.
    uploaded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: customer | provider
    actor_role: Mapped[str] = mapped_column(String(20), nullable=False)
    file_url: Mapped[str] = mapped_column(String(600), nullable=False)
    #: image | file — what the client should render versus offer to download.
    file_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="image", server_default="image"
    )
    #: The sanitised upload name, kept only for documents: an image is shown,
    #: but a file needs something to label the download link with.
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    caption: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    quotation: Mapped["ServiceQuotation"] = relationship(back_populates="attachments")


class BookingDispute(Base):
    """A customer's open complaint about work they paid for.

    The booking already had a `disputed` status and an admin endpoint to
    settle it, but nothing in between: no statement of what went wrong, no
    answer from the provider, and no evidence. An administrator was asked to
    decide where someone's money goes from a status and a free-text note.

    Raised by the customer only, matching the state machine. A provider does
    not need this route — their protection against a customer who simply
    stops replying is `auto_release_at`, which pays them without anyone's
    agreement. What a provider needs is the right of reply, which is
    `respondent_statement` below.

    Resolution mirrors the escrow vocabulary rather than inventing a second
    one: settling `completed` releases the hold to the provider, `cancelled`
    returns it to the customer.
    """

    __tablename__ = "booking_disputes"
    __table_args__ = (
        CheckConstraint(
            "status IN ('open','resolved','withdrawn')", name="ck_booking_disputes_status"
        ),
        CheckConstraint(
            "resolution IS NULL OR resolution IN ('completed','cancelled')",
            name="ck_booking_disputes_resolution",
        ),
        CheckConstraint(
            "raised_by_role IN ('customer','provider')",
            name="ck_booking_disputes_raised_by_role",
        ),
        #: One live dispute per booking. Partial rather than a plain unique
        #: constraint because a booking settled once and disputed again later
        #: is a real sequence, and the history of the first must survive it.
        Index(
            "uq_booking_disputes_one_open",
            "booking_id",
            unique=True,
            postgresql_where=text("status = 'open'"),
        ),
        Index("ix_booking_disputes_status_created", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    #: Human reference for support to quote back, same idea as
    #: `Booking.booking_number`.
    reference: Mapped[str] = mapped_column(
        String(30), unique=True, index=True, nullable=False
    )
    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    raised_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: customer | provider
    raised_by_role: Mapped[str] = mapped_column(String(20), nullable=False)

    #: A short vocabulary so the queue can be grouped and the common cases
    #: counted. Free text alone cannot answer "how often is work unfinished".
    reason_code: Mapped[str] = mapped_column(String(40), nullable=False)
    #: What the customer says happened, in their words.
    description: Mapped[str] = mapped_column(Text, nullable=False)
    #: What the customer wants: a refund, the work finished, a partial.
    #: Recorded rather than inferred, because a complaint about a late job
    #: and a demand for a full refund are different asks.
    desired_outcome: Mapped[str | None] = mapped_column(String(40), nullable=True)

    #: The provider's answer. Null until they reply, which the workspace
    #: shows as "awaiting response" rather than as agreement.
    respondent_statement: Mapped[str | None] = mapped_column(Text, nullable=True)
    respondent_responded_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    #: open | resolved | withdrawn
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="open", server_default="open", index=True
    )
    #: completed | cancelled — which way an admin settled it.
    resolution: Mapped[str | None] = mapped_column(String(20), nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    resolved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    booking: Mapped["Booking"] = relationship(back_populates="disputes")
    evidence: Mapped[list["BookingDisputeEvidence"]] = relationship(
        back_populates="dispute",
        cascade="all, delete-orphan",
        order_by="BookingDisputeEvidence.created_at",
    )


class BookingDisputeEvidence(Base):
    """A file either side filed to support their account of the work."""

    __tablename__ = "booking_dispute_evidence"
    __table_args__ = (
        CheckConstraint(
            "actor_role IN ('customer','provider','admin')",
            name="ck_dispute_evidence_actor_role",
        ),
        CheckConstraint(
            "file_kind IN ('image','file')", name="ck_dispute_evidence_file_kind"
        ),
        Index("ix_dispute_evidence_dispute", "dispute_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    dispute_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("booking_disputes.id", ondelete="CASCADE"),
        nullable=False,
    )
    uploaded_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    #: customer | provider | admin — whose evidence this is. Admin appears
    #: when support files something gathered off-platform, e.g. a call note.
    actor_role: Mapped[str] = mapped_column(String(20), nullable=False)
    file_url: Mapped[str] = mapped_column(String(600), nullable=False)
    file_kind: Mapped[str] = mapped_column(
        String(20), nullable=False, default="image", server_default="image"
    )
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: What this file is meant to show. A photograph without it is an
    #: argument the reader has to reconstruct.
    caption: Mapped[str | None] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    dispute: Mapped["BookingDispute"] = relationship(back_populates="evidence")


class ServiceReview(Base):
    """A review tied to one completed booking.

    The booking FK is unique, which is the whole anti-gaming mechanism: a
    review cannot exist without a booking, and a booking can carry only one.
    Eligibility (completed, and the reviewer is the customer) is checked in
    the service layer; uniqueness is guaranteed here where it cannot be raced.
    """

    __tablename__ = "service_reviews"
    __table_args__ = (
        CheckConstraint("rating BETWEEN 1 AND 5", name="ck_service_reviews_rating"),
        UniqueConstraint("booking_id", name="uq_service_reviews_booking"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    booking_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False
    )
    service_id: Mapped[str] = mapped_column(
        String(100), ForeignKey("services.id", ondelete="CASCADE"), nullable=False, index=True
    )
    store_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    customer_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_response: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: published | pending | hidden — moderation, mirroring product reviews.
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="published", server_default="published", index=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
