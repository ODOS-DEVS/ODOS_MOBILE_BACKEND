"""Request and response shapes for the services marketplace.

The booking request shape is the security boundary: it accepts *choices*
only. There is no price, total, commission or duration field anywhere in an
inbound model, so a client cannot propose what it should be charged even by
accident. Amounts appear in responses, computed by `service_pricing`.
"""

import uuid
from datetime import UTC, date, datetime, time
from enum import Enum
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from app.models.service import (
    BOOKING_TYPES,
    LOCATION_MODES,
    PAYMENT_TIMINGS,
    PREFERRED_TIME_WINDOWS,
    PRICING_MODELS,
)
from app.schemas.money import PriceIn, parse_price
from app.services.finance_math import MAX_AMOUNT
from app.services.service_disputes import (
    DISPUTE_OUTCOMES_SOUGHT,
    DISPUTE_REASONS,
)


def _cedis_or_free(value: float) -> float:
    return parse_price(value) or 0.0 if value else 0.0


#: A listing's own price: whole pesewas up to what a payment can hold. Nothing is allowed, for free work.
ListPrice = Annotated[float, Field(ge=0), AfterValidator(_cedis_or_free)]
#: One line someone typed. Spaces around it don't count towards its length.
Words = Annotated[str, StringConstraints(strip_whitespace=True)]
Line = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
TWO_WEEKS = 60 * 24 * 14
#: A time on the shop's own clock. An offset sent with it can't be compared with one sent without.
ClockTime = Annotated[time, AfterValidator(lambda value: value.replace(tzinfo=None))]

# --------------------------------------------------------------------------
# Categories
# --------------------------------------------------------------------------

class ServiceCategoryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    slug: str
    title: str
    subtitle: str | None = None
    description: str | None = None
    icon: str | None = None
    image_url: str | None = None
    parent_id: str | None = None
    sort_order: int = 0
    #: Writable through ServiceCategoryWrite but, until now, never returned -- so the admin
    #: dashboard listed deactivated categories as active and `DELETE` (which deactivates rather
    #: than removing) appeared to do nothing. Additive and optional, so existing clients that
    #: ignore it are unaffected.
    is_active: bool = True


class ServiceCategoryWrite(BaseModel):
    slug: str = Field(min_length=2, max_length=80)
    title: str = Field(min_length=2, max_length=120)
    subtitle: str | None = Field(default=None, max_length=160)
    description: str | None = None
    icon: str | None = Field(default=None, max_length=60)
    image_key: str | None = Field(default=None, max_length=100)
    image_url: str | None = Field(default=None, max_length=500)
    parent_id: str | None = None
    sort_order: int = 0
    is_active: bool = True

    @field_validator("parent_id")
    @classmethod
    def blank_means_top_level(cls, value: str | None) -> str | None:
        return value or None

    @field_validator("slug")
    @classmethod
    def normalise_slug(cls, value: str) -> str:
        return value.strip().lower().replace(" ", "-")


# --------------------------------------------------------------------------
# Listings
# --------------------------------------------------------------------------

class ServicePackageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    slug: str
    title: str
    description: str | None = None
    price: float
    duration_minutes: int | None = None
    inclusions: list[str] | None = None
    min_quantity: int = 1
    sort_order: int = 0


class ServiceAddonRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    slug: str
    title: str
    description: str | None = None
    price: float
    duration_minutes: int = 0
    max_quantity: int = 1
    sort_order: int = 0


class ServicePackageWrite(BaseModel):
    """One line on a provider's menu.

    For most Ghanaian trades the packages *are* the pricing: a braider has a
    menu, not a rate. `inclusions` is what the customer actually reads --
    "hair included", "wash before braiding" -- and is the difference between
    a price and an offer.
    """

    title: Words = Field(min_length=2, max_length=140)
    description: str | None = Field(default=None, max_length=1000)
    price: ListPrice
    #: Stored in minutes, written by the UI as "half a day". Optional: plenty
    #: of work has no predictable length.
    duration_minutes: int | None = Field(default=None, gt=0, le=TWO_WEEKS)
    #: What the customer gets, one line each.
    inclusions: list[Line] = Field(default_factory=list, max_length=20)
    #: Smallest order: fifty plates, ten shirts.
    min_quantity: int = Field(default=1, ge=1, le=10_000)
    is_active: bool = True
    sort_order: int = Field(default=0, ge=0, le=999)


class ServiceAddonWrite(BaseModel):
    """An extra a customer can add to a booking.

    Separate from a package because it is chosen *alongside* one, may be
    taken more than once, and adds its own time to the job.
    """

    title: Words = Field(min_length=2, max_length=140)
    description: str | None = Field(default=None, max_length=1000)
    price: ListPrice
    duration_minutes: int = Field(default=0, ge=0, le=60 * 24)
    max_quantity: int = Field(default=1, ge=1, le=100)
    is_active: bool = True
    sort_order: int = Field(default=0, ge=0, le=999)


class ServiceImageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    image_url: str | None = None
    caption: str | None = None
    is_portfolio: bool = False
    sort_order: int = 0


class ServiceSortOption(str, Enum):
    """How a discovery list may be ordered.

    Deliberately short. A sort menu of fifteen obscure options is a menu nobody
    reads; these are the five questions a customer actually asks of a list of
    tradespeople.
    """

    RELEVANCE = "relevance"
    RATING = "rating"
    PRICE_LOW = "price_low"
    PRICE_HIGH = "price_high"
    NEWEST = "newest"
    POPULAR = "popular"


class ServiceSummaryRead(BaseModel):
    """The card shape used by discovery lists."""

    model_config = ConfigDict(from_attributes=True)

    id: str
    slug: str
    title: str
    summary: str | None = None
    store_id: str
    category_id: str | None = None
    pricing_model: str
    booking_type: str
    base_price: float
    #: The lowest price actually on sale -- the cheapest active package where
    #: there is a menu, the base price otherwise. `base_price` alone
    #: advertised figures no customer could buy at.
    from_price: float | None = None
    currency: str
    duration_minutes: int | None = None
    location_modes: list[str] | None = None
    rating: float | None = None
    review_count: int = 0
    #: How many bookings this listing has completed. Already on the detail
    #: shape; absent here meant discovery could not say "popular" or sort by it
    #: without fetching every listing individually.
    booking_count: int = 0
    #: The business behind the listing. A card that cannot name who is doing
    #: the work cannot answer the first question a customer asks of it.
    provider_name: str | None = None
    provider_verification: str | None = None
    provider_city: str | None = None
    image_url: str | None = None
    #: Where the listing is in its lifecycle. Defaulted so older clients that
    #: have never seen it keep parsing this payload unchanged. Mainly for the
    #: provider's own list, which previously showed no way to tell a live
    #: listing from one still waiting on review.
    status: str = "active"



class ServicePageRead(BaseModel):
    """One page of discovery results, with the size of the whole set.

    `GET /api/services` returns a bare array and is left exactly as it is --
    the website and the app both consume that shape today. Discovery needs the
    total as well, to say "42 results" honestly and to know when to stop
    paging, so it asks a different endpoint rather than changing one that
    already has callers.
    """

    items: list[ServiceSummaryRead]
    #: Matching listings in total, ignoring limit and offset.
    total: int
    #: Whether another page exists, so a client need not do the arithmetic.
    has_more: bool

class ServiceReviewPublicRead(BaseModel):
    """One published review of a service.

    The reviewer is named, not identified: a first name and an initial is what
    the product reviews show, and a service review carries the same weight
    without handing a stranger a full name attached to an address they visited.
    """

    id: uuid.UUID
    rating: int
    comment: str | None = None
    provider_response: str | None = None
    reviewer_name: str
    created_at: datetime


class ServiceReviewPublicPageRead(BaseModel):
    """Published reviews for one listing, with the whole count.

    The detail page has always shown an aggregate -- "4.5 · 15 reviews" -- and
    there was no endpoint behind it, so the number was the only thing a shopper
    could ever see. `total` here is the number of published reviews, which is
    what the page claims.
    """

    items: list[ServiceReviewPublicRead]
    total: int
    has_more: bool


class ServiceProviderRead(BaseModel):
    """The business behind a listing, carried by the listing itself.

    The website used to find this by scanning `/catalog/stores` for a matching
    id. That list is the shopper's "shops on ODOS" and drops stores with
    nothing to sell — so a services-only provider was never in it, the lookup
    returned nothing, and the detail page rendered no provider at all. The
    page answered how much and when, and never who.

    Carried here instead, so the answer travels with the thing being sold and
    does not depend on an unrelated catalogue.
    """

    store_id: str
    slug: str
    name: str
    city: str | None = None
    verification: str
    headline: str | None = None
    years_experience: int | None = None
    rating: float | None = None
    logo_url: str | None = None
    cover_url: str | None = None
    bio: str | None = None
    credentials: list[str] = []
    service_areas: list[str] = []
    member_since: date | None = None
    #: Bookings this provider has completed, across all their listings.
    completed_jobs: int | None = None
    #: Published reviews across all their listings.
    review_count: int | None = None


class ProjectImageRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    image_url: str
    caption: str | None = None
    #: gallery | before | after. Before and after frames pair by order.
    kind: str = "gallery"
    sort_order: int = 0


class ProjectRead(BaseModel):
    """One piece of past work, as the public page and the provider see it."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    service_id: str | None = None
    title: str
    summary: str | None = None
    description: str | None = None
    location: str | None = None
    completed_on: date | None = None
    duration_label: str | None = None
    tags: list[str] | None = None
    is_published: bool = True
    sort_order: int = 0
    cover_url: str | None = None
    images: list[ProjectImageRead] = []


class ProjectWrite(BaseModel):
    """What a provider sends to add or change a project. Photographs go separately."""

    title: Words = Field(min_length=2, max_length=160)
    summary: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=5000)
    location: str | None = Field(default=None, max_length=160)
    completed_on: date | None = None
    duration_label: str | None = Field(default=None, max_length=80)
    tags: list[str] = Field(default_factory=list, max_length=8)
    #: The listing this shows off; null shows it on every listing of the store.
    service_id: str | None = None
    is_published: bool = True
    sort_order: int = Field(default=0, ge=0, le=9_999)

    @field_validator("summary", "description", "location", "duration_label", mode="before")
    @classmethod
    def _strip(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value

    @field_validator("completed_on")
    @classmethod
    def _already_done(cls, value: date | None) -> date | None:
        if value and value > datetime.now(UTC).date():
            raise ValueError("Past work can't have a day that hasn't come yet.")
        return value

    @field_validator("tags")
    @classmethod
    def _clean_tags(cls, value: list[str]) -> list[str]:
        seen: list[str] = []
        for tag in value:
            tag = (tag or "").strip()[:40]
            if tag and tag.lower() not in {t.lower() for t in seen}:
                seen.append(tag)
        return seen


class ServiceDetailRead(ServiceSummaryRead):
    description: str | None = None
    payment_timing: str
    service_areas: list[str] | None = None
    lead_time_hours: int
    max_advance_days: int
    requirements_note: str | None = None
    cancellation_policy: str | None = None
    #: D23: the refund terms. Both null = no policy, full refund.
    cancellation_free_hours: int | None = None
    cancellation_fee_percent: int | None = None
    booking_count: int = 0
    packages: list[ServicePackageRead] = []
    addons: list[ServiceAddonRead] = []
    images: list[ServiceImageRead] = []
    #: Who is doing the work. See ServiceProviderRead.
    provider: ServiceProviderRead | None = None
    #: Published past work: this listing's first, then the provider's general projects.
    projects: list[ProjectRead] = []


class OwnServiceRead(ServiceDetailRead):
    """A listing read by its own provider, who has to see why it was sent back."""

    rejection_reason: str | None = None


class ServiceWrite(BaseModel):
    """Provider-supplied listing fields.

    `status` is absent on purpose: publication goes through the controller's
    submit/approve path, so a provider cannot self-approve a listing into the
    public catalogue by setting a field.
    """

    title: Words = Field(min_length=3, max_length=255)
    summary: str | None = Field(default=None, max_length=300)
    description: str | None = Field(default=None, max_length=10_000)
    category_id: str | None = None
    subcategory_id: str | None = None
    pricing_model: str = "fixed"
    booking_type: str = "request"
    payment_timing: str = "upfront"
    base_price: ListPrice = 0.0
    duration_minutes: int | None = Field(default=None, gt=0, le=TWO_WEEKS)
    buffer_minutes: int = Field(default=0, ge=0, le=240)
    location_modes: list[str] | None = None
    service_areas: list[Line] | None = Field(default=None, max_length=40)
    lead_time_hours: int = Field(default=2, ge=0, le=720)
    max_advance_days: int = Field(default=60, ge=1, le=365)
    requirements_note: str | None = None
    cancellation_policy: str | None = None
    #: D23: free to cancel up to this many hours before the start ...
    cancellation_free_hours: int | None = Field(default=None, ge=0, le=720)
    #: ... after which the provider keeps this share of the payment.
    cancellation_fee_percent: int | None = Field(default=None, ge=0, le=100)

    @field_validator("pricing_model")
    @classmethod
    def known_pricing_model(cls, value: str) -> str:
        if value not in PRICING_MODELS:
            raise ValueError(f"Pricing model must be one of {', '.join(PRICING_MODELS)}.")
        return value

    @field_validator("booking_type")
    @classmethod
    def known_booking_type(cls, value: str) -> str:
        if value not in BOOKING_TYPES:
            raise ValueError(f"Booking type must be one of {', '.join(BOOKING_TYPES)}.")
        return value

    @field_validator("payment_timing")
    @classmethod
    def known_payment_timing(cls, value: str) -> str:
        if value not in PAYMENT_TIMINGS:
            raise ValueError(f"Payment timing must be one of {', '.join(PAYMENT_TIMINGS)}.")
        return value

    @field_validator("location_modes")
    @classmethod
    def known_location_modes(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        unknown = sorted(set(value) - set(LOCATION_MODES))
        if unknown:
            raise ValueError(f"Unknown location option: {', '.join(unknown)}.")
        return value


# --------------------------------------------------------------------------
# Availability
# --------------------------------------------------------------------------

class WorkingStyle(BaseModel):
    """Whether one person does every service, so one booking takes the time for all."""

    model_config = ConfigDict(from_attributes=True)

    works_alone: bool


class AvailabilityRuleWrite(BaseModel):
    weekday: int = Field(ge=0, le=6)
    start_time: ClockTime
    end_time: ClockTime

    @field_validator("end_time")
    @classmethod
    def end_after_start(cls, value: time, info) -> time:
        start = info.data.get("start_time")
        if start and value <= start:
            raise ValueError("Closing time must be after opening time.")
        return value


class AvailabilityRuleRead(AvailabilityRuleWrite):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    is_active: bool = True


class AvailabilityExceptionWrite(BaseModel):
    exception_date: date
    is_available: bool = False
    start_time: ClockTime | None = None
    end_time: ClockTime | None = None
    note: str | None = Field(default=None, max_length=255)
    #: Null closes the date for every service the store runs.
    service_id: str | None = None

    @model_validator(mode="after")
    def hours_make_sense(self) -> "AvailabilityExceptionWrite":
        if not self.is_available:
            return self
        if (self.start_time is None) != (self.end_time is None):
            raise ValueError("Give both an opening and a closing time.")
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            raise ValueError("Closing time must be after opening time.")
        return self

    @field_validator("service_id")
    @classmethod
    def blank_means_every_service(cls, value: str | None) -> str | None:
        return value or None


class AvailabilityExceptionRead(BaseModel):
    id: uuid.UUID
    exception_date: date
    is_available: bool
    start_time: time | None = None
    end_time: time | None = None
    note: str | None = None
    #: Null when it covers every service the store runs.
    service_id: str | None = None

    model_config = ConfigDict(from_attributes=True)


class SlotRead(BaseModel):
    start_at: datetime
    end_at: datetime


# --------------------------------------------------------------------------
# Bookings
# --------------------------------------------------------------------------

class AddonSelectionWrite(BaseModel):
    """A chosen extra. Price comes from the database, never from here."""

    addon_id: uuid.UUID
    quantity: int = Field(default=1, ge=1, le=50)


class BookingQuoteRequest(BaseModel):
    """Ask what a configuration would cost, without booking it."""

    package_id: uuid.UUID | None = None
    addons: list[AddonSelectionWrite] = []
    hours: float | None = Field(default=None, gt=0, le=24)


class BookingCreate(BookingQuoteRequest):
    start_at: datetime | None = None
    #: What the customer asked for when there was no slot to pick. A
    #: by-request service has no appointment length, so the calendar cannot
    #: offer times -- but the customer still has a day in mind, and throwing
    #: it away means the provider asks again in chat.
    preferred_date: date | None = None
    preferred_time_window: str | None = None
    location_mode: str | None = None
    location_address: str | None = Field(default=None, max_length=500)
    location_city: str | None = Field(default=None, max_length=120)
    customer_note: str | None = Field(default=None, max_length=2000)
    #: Client-generated, one per booking attempt. Replaying it returns the
    #: booking already made instead of making a second one.
    idempotency_key: str | None = Field(default=None, max_length=64)

    @field_validator("location_mode")
    @classmethod
    def known_location_mode(cls, value: str | None) -> str | None:
        if value is not None and value not in LOCATION_MODES:
            raise ValueError("Unknown location option.")
        return value

    @field_validator("preferred_time_window")
    @classmethod
    def known_window(cls, value: str | None) -> str | None:
        if value is not None and value not in PREFERRED_TIME_WINDOWS:
            raise ValueError("Unknown time window.")
        return value


class PricedAddonRead(BaseModel):
    title: str
    unit_price: float
    quantity: int
    line_total: float


class BookingQuoteRead(BaseModel):
    """What the backend says a configuration costs."""

    currency: str
    base_amount: float
    addons_amount: float
    total_amount: float
    deposit_amount: float
    due_now: float
    duration_minutes: int
    addons: list[PricedAddonRead] = []


class BookingAddonRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    title: str
    unit_price: float
    quantity: int
    line_total: float


class BookingStatusEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    from_status: str | None = None
    to_status: str
    actor_role: str
    note: str | None = None
    created_at: datetime


# ---------------------------------------------------------------- team

class TeamMemberWrite(BaseModel):
    """What a provider sends when adding or editing someone on their team."""

    full_name: Words = Field(min_length=2, max_length=160)
    role_title: str | None = Field(default=None, max_length=120)
    phone_number: str | None = Field(default=None, max_length=30)
    email: str | None = Field(default=None, max_length=255)
    avatar_url: str | None = Field(default=None, max_length=500)
    specialties: list[str] = Field(default_factory=list, max_length=10)
    #: Off unless asked for. Naming an employee on a public page is the
    #: provider's decision, not a side effect of adding them to a rota.
    is_public: bool = False
    is_active: bool = True
    sort_order: int = Field(default=0, ge=0, le=9_999)

    @field_validator("role_title", "phone_number", "email", "avatar_url", mode="before")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        return value.strip() or None

    @field_validator("specialties", mode="before")
    @classmethod
    def _clean_specialties(cls, value: list[str] | None) -> list[str]:
        if value is not None and not isinstance(value, list):
            return value
        seen: list[str] = []
        for entry in value or []:
            cleaned = " ".join(str(entry).split())[:120]
            if cleaned and cleaned not in seen:
                seen.append(cleaned)
        return seen[:10]


class TeamMemberRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    store_id: str
    user_id: uuid.UUID | None = None
    full_name: str
    role_title: str | None = None
    phone_number: str | None = None
    email: str | None = None
    avatar_url: str | None = None
    specialties: list[str] = Field(default_factory=list)
    is_public: bool = False
    is_active: bool = True
    sort_order: int = 0

    @field_validator("specialties", mode="before")
    @classmethod
    def _null_is_empty(cls, value: list[str] | None) -> list[str]:
        return value or []


class PublicTeamMemberRead(BaseModel):
    """The team as a customer sees it.

    Contact details are deliberately absent. A provider listing their staff on
    a profile is not consenting to publish those people's phone numbers, and
    the customer reaches the business, not the individual.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    full_name: str
    role_title: str | None = None
    avatar_url: str | None = None
    specialties: list[str] = Field(default_factory=list)

    @field_validator("specialties", mode="before")
    @classmethod
    def _null_is_empty(cls, value: list[str] | None) -> list[str]:
        return value or []


class BookingRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    booking_number: str
    service_id: str
    store_id: str
    status: str
    booking_type: str
    scheduled_start_at: datetime | None = None
    scheduled_end_at: datetime | None = None
    location_mode: str | None = None
    location_address: str | None = None
    location_city: str | None = None
    customer_note: str | None = None
    currency: str
    base_amount: float
    addons_amount: float
    total_amount: float
    deposit_amount: float
    amount_paid: float
    payment_status: str
    payment_deadline_at: datetime | None = None
    confirmed_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime
    #: What the customer asked for when there was no slot to pick. The vendor
    #: queue showed "No time scheduled yet" on bookings that had been dated,
    #: because nothing carried the answer back out.
    preferred_date: date | None = None
    preferred_time_window: str | None = None
    #: The tier bought, so a booking can be read without re-fetching the
    #: listing and guessing which package the amount corresponds to.
    package_id: uuid.UUID | None = None
    package_title: str | None = None
    service_title: str | None = None
    #: The business doing the work. A booking is read as "X accepted", and
    #: without this the only name to hand was the listing's.
    provider_name: str | None = None
    #: upfront | free. Decides whether the provider may accept a booking
    #: straight to confirmed, or must ask for payment first.
    payment_timing: str = "upfront"
    #: Who the job is for. No contact details: those stay behind the chat.
    customer_name: str | None = None
    #: The enquiry this booking was raised from, when it was quoted rather
    #: than booked off the catalogue.
    quotation_reference: str | None = None
    #: Customer and provider are the same person. Only possible on rows made
    #: before self-bookings were refused; nothing can act on them.
    is_self_booking: bool = False
    #: Whether the customer has already left their one review. Defaulted so an
    #: older client that has never seen the field keeps parsing the payload,
    #: and present so a client can stop offering a review the API will refuse.
    has_review: bool = False
    #: Whether the customer is still to say the work is done, so a list can ask
    #: for that rather than for a review. Null from a server older than the field.
    awaiting_confirmation: bool | None = None
    #: Who is going, when the provider has said. Null is the normal state and
    #: the only one a one-person trade ever has. Defaulted so a client that
    #: has never seen the field keeps parsing the payload.
    #:
    #: Carries no contact details: the customer reaches the business, not the
    #: individual, and a provider naming their staff is not publishing those
    #: people's phone numbers.
    assigned_member: PublicTeamMemberRead | None = None
    #: The cancellation terms this booking was made under (D25), copied from
    #: the listing at booking time. The refund is worked out from these, not
    #: from the listing's current terms, so a cancel preview must read them
    #: here. Null on bookings made before the snapshot: those refund in full.
    cancellation_free_hours: int | None = None
    cancellation_fee_percent: int | None = None
    addons: list[BookingAddonRead] = []


class BookingDetailRead(BookingRead):
    #: Provider's cut, shown only to the provider and admins; the controller
    #: omits it for customers, for whom it is neither useful nor their business.
    provider_net_amount: float | None = None
    commission_amount: float | None = None
    status_history: list[BookingStatusEventRead] = []


class BookingTransitionRequest(BaseModel):
    """Ask to move a booking. The state machine decides if it may."""

    to_status: str
    note: str | None = Field(default=None, max_length=500)


class ProviderServicesState(BaseModel):
    """Whether a vendor can list services yet.

    Answers the question a 403 cannot: a refusal tells a client it was
    refused, not whether that is because this shop has services switched off
    or because the marketplace is unavailable. The website showed the second
    message for the first situation.
    """

    has_store: bool
    services_enabled: bool
    #: unverified | pending | verified. Services can be drafted as soon as
    #: they are enabled; this tracks the separate store-level review.
    verification: str
    #: Whether an application has actually been submitted. Not the same as
    #: `verification == "pending"`: stores switched on before applications
    #: existed sit pending with nothing behind them, and those vendors need
    #: to be invited to apply rather than told to wait.
    applied: bool = False
    applied_at: datetime | None = None
    #: unverified | pending | changes_requested | verified.
    #: The gate, stated rather than inferred. Drafting is always allowed.
    can_submit_listings: bool = False
    #: True when this shop is an approved, verified product vendor: completing
    #: the provider profile activates services at once, with no second
    #: review (decision D7, INT-008). Listings are still moderated.
    profile_only: bool = False
    #: Why an application was turned down, so a refusal is actionable.
    rejection_reason: str | None = None
    #: What a reviewer still needs. Separate from `rejection_reason` so a
    #: client never has to guess whether a message is a refusal or a question.
    changes_requested: str | None = None
    reviewed_at: datetime | None = None

    # --- The answers already on file ------------------------------------
    # Carried so a vendor asked for one more thing is correcting an answer
    # rather than retyping all of them. The application form claimed to
    # pre-fill from these long before anything sent them.
    headline: str | None = None
    bio: str | None = None
    years_experience: int | None = None
    category_ids: list[str] = []
    service_areas: list[str] = []
    location_modes: list[str] = []
    credentials: list[str] = []
    portfolio_urls: list[str] = []


class ProviderApplicationWrite(BaseModel):
    """What a vendor answers to be listed as a service provider.

    Short on purpose. This shop is already a vetted ODOS vendor -- identity
    and business registration were checked at intake -- so nothing here asks
    for a Ghana Card or a certificate of incorporation again. It collects
    only what is new: the trades, the coverage, and evidence of the work.

    Everything is optional except the trades and a headline, because a
    half-finished application that can be saved and improved beats a
    complete one that is never started.
    """

    headline: str = Field(min_length=3, max_length=160)
    bio: str | None = Field(default=None, max_length=2000)
    years_experience: int | None = Field(default=None, ge=0, le=80)
    #: Service category ids. At least one: an administrator reviewing this
    #: needs to know what trade they are being asked to vouch for.
    category_ids: list[str] = Field(min_length=1, max_length=12)
    service_areas: list[str] = Field(default_factory=list, max_length=40)
    location_modes: list[str] = Field(default_factory=list, max_length=3)
    #: Free text, one per line in the UI: "Certified by GhIE", "NVTI Grade 1".
    credentials: list[str] = Field(default_factory=list, max_length=12)
    #: Photographs of finished work. For most trades this is the application.
    portfolio_urls: list[str] = Field(default_factory=list, max_length=12)

    @field_validator("headline")
    @classmethod
    def headline_is_not_blank(cls, value: str) -> str:
        """`min_length=3` counts spaces, so "   " satisfied it and was stored verbatim.

        This is the provider's public title — the line a shopper reads above their listings —
        so a blank one is a shop with no name on the storefront. Stripped here rather than in
        the controller so no caller can route around it.
        """
        cleaned = value.strip()
        if len(cleaned) < 3:
            raise ValueError("Give your service business a headline of at least 3 characters.")
        return cleaned

    @field_validator("location_modes")
    @classmethod
    def known_location_modes(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - set(LOCATION_MODES))
        if unknown:
            raise ValueError(f"Unknown location option: {', '.join(unknown)}.")
        return value

    @model_validator(mode="after")
    def coverage_is_answerable(self) -> "ProviderApplicationWrite":
        """Where the work happens, and how far they travel for it.

        Both rules already exist for the PRODUCT vendor application in
        `vendor_controller.py` — same business, same questions — and the wording here is
        copied from it so a vendor meets one rule, not two spellings of it. This path simply
        never applied them: an application with no location modes at all, or one that travels
        to the customer while naming no areas, was accepted and written to the store.

        A provider who only works from their own premises or online is not asked for
        coverage; for them the question is not worth asking.
        """
        if not self.location_modes:
            raise ValueError(
                "Say where the work happens: at your place, the customer's, online, "
                "or agreed each time."
            )
        travels = {"customer", "agreed"} & set(self.location_modes)
        if travels and not [area for area in self.service_areas if area.strip()]:
            raise ValueError("List the towns or areas you travel to.")
        return self


class ProviderApplicationRead(BaseModel):
    """One provider application, as an administrator reviews it.

    Flattened off `stores` rather than given its own table: the answers are
    the provider's current profile, and keeping a separate copy would let the
    two drift so that what was approved is not what the public then sees.
    """

    model_config = ConfigDict(from_attributes=True)

    store_id: str = Field(validation_alias="id")
    store_name: str = Field(validation_alias="title")
    slug: str
    verification: str = Field(validation_alias="provider_verification")
    applied_at: datetime | None = Field(default=None, validation_alias="provider_applied_at")
    headline: str | None = Field(default=None, validation_alias="provider_headline")
    bio: str | None = Field(default=None, validation_alias="provider_bio")
    years_experience: int | None = Field(
        default=None, validation_alias="provider_years_experience"
    )
    category_ids: list[str] = Field(
        default_factory=list, validation_alias="provider_category_ids"
    )
    service_areas: list[str] = Field(
        default_factory=list, validation_alias="provider_service_areas"
    )
    location_modes: list[str] = Field(
        default_factory=list, validation_alias="provider_location_modes"
    )
    credentials: list[str] = Field(
        default_factory=list, validation_alias="provider_credentials"
    )
    portfolio_urls: list[str] = Field(
        default_factory=list, validation_alias="provider_portfolio_urls"
    )
    rejection_reason: str | None = Field(
        default=None, validation_alias="provider_rejection_reason"
    )
    #: What a reviewer asked for, when `verification` is `changes_requested`.
    #: Carried separately from `rejection_reason` so a client never has to
    #: guess whether a message is a refusal or a question.
    changes_requested: str | None = Field(
        default=None, validation_alias="provider_changes_requested"
    )
    reviewed_at: datetime | None = Field(
        default=None, validation_alias="provider_reviewed_at"
    )

    @field_validator(
        "category_ids", "service_areas", "location_modes", "credentials", "portfolio_urls",
        mode="before",
    )
    @classmethod
    def none_is_empty(cls, value):
        """These columns are nullable; a list is what every caller wants."""
        return value or []


#: What a reviewer can do with an application.
APPLICATION_DECISIONS = ("approve", "reject", "request_changes")

#: Where a provider application can stand. `changes_requested` is open and
#: waiting on the vendor; `pending` is open and waiting on us.
PROVIDER_VERIFICATIONS = ("unverified", "pending", "changes_requested", "verified")


class ProviderApplicationDecision(BaseModel):
    """An administrator's answer to one application.

    Three outcomes, not two. Most incomplete applications are not bad ones --
    an unreadable certificate or a three-image portfolio is a question, and
    refusing it both reads as a verdict and costs the vendor their standing
    while they fix a photograph.

    `approved` is still accepted so existing clients keep working; it maps
    onto `approve`/`reject`. New callers should send `decision`.
    """

    #: Preferred. Omitted only by clients written before `request_changes`
    #: existed, which still send `approved`.
    decision: str | None = None
    approved: bool | None = None
    #: Required for anything but an approval. A refusal or a request a vendor
    #: cannot act on just produces an identical re-application.
    reason: str | None = Field(default=None, max_length=1000)

    @field_validator("decision")
    @classmethod
    def known_decision(cls, value: str | None) -> str | None:
        if value is not None and value not in APPLICATION_DECISIONS:
            raise ValueError(
                f"Decision must be one of: {', '.join(APPLICATION_DECISIONS)}."
            )
        return value

    @model_validator(mode="after")
    def one_clear_decision(self):
        if self.decision is None:
            if self.approved is None:
                raise ValueError("Say what the decision is.")
            # Legacy shape: a boolean is still an unambiguous answer.
            self.decision = "approve" if self.approved else "reject"
        elif self.approved is not None:
            expected = self.decision == "approve"
            if self.approved != expected:
                raise ValueError(
                    "`decision` and `approved` disagree; send only `decision`."
                )

        if self.decision != "approve" and not (self.reason or "").strip():
            if self.decision == "reject":
                raise ValueError("Say why the application was turned down.")
            raise ValueError("Say what the vendor still needs to provide.")
        return self

    @property
    def resolved_decision(self) -> str:
        """The decision to act on, after the legacy shape is folded in."""
        return self.decision or ("approve" if self.approved else "reject")


class DisputeEvidenceRead(BaseModel):
    """One file filed in support of a side's account of the work."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    actor_role: str
    file_url: str
    file_kind: str
    file_name: str | None = None
    caption: str | None = None
    created_at: datetime


class DisputeOpenWrite(BaseModel):
    """A customer opening a case against work they paid for."""

    reason_code: str
    #: Long enough to be investigable. A one-word complaint only produces a
    #: support thread that asks these questions anyway.
    description: str = Field(min_length=20, max_length=4000)
    desired_outcome: str | None = None

    @field_validator("reason_code")
    @classmethod
    def known_reason(cls, value: str) -> str:
        if value not in DISPUTE_REASONS:
            raise ValueError("Choose a reason for the dispute.")
        return value

    @field_validator("desired_outcome")
    @classmethod
    def known_outcome(cls, value: str | None) -> str | None:
        if value is not None and value not in DISPUTE_OUTCOMES_SOUGHT:
            raise ValueError("Choose what you would like done about it.")
        return value


class DisputeRespondWrite(BaseModel):
    """The provider's account of the same work."""

    statement: str = Field(min_length=20, max_length=4000)


class DisputeRead(BaseModel):
    """A dispute as either party reads it back.

    Both sides see the same record -- the complaint, the reply, and every
    file. Showing a provider an accusation without its evidence, or a customer
    a resolution without its reasoning, is how a settled case still feels
    arbitrary.

    `resolution_note` is included deliberately: the parties are entitled to
    know why it went the way it did.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    reference: str
    booking_id: uuid.UUID
    raised_by_role: str
    reason_code: str
    description: str
    desired_outcome: str | None = None
    respondent_statement: str | None = None
    respondent_responded_at: datetime | None = None
    status: str
    resolution: str | None = None
    resolution_note: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime
    evidence: list[DisputeEvidenceRead] = []

    @property
    def awaiting_response(self) -> bool:
        return self.status == "open" and self.respondent_statement is None


class AdminDisputeRead(DisputeRead):
    """The dispute desk's view: the case plus who and what it is about.

    An administrator settling this needs the booking beside the argument.
    Opening four screens to find out how much is held and who the provider is
    is how the wrong number gets refunded.
    """

    booking_number: str | None = None
    booking_status: str | None = None
    service_title: str | None = None
    store_id: str | None = None
    store_name: str | None = None
    customer_name: str | None = None
    provider_name: str | None = None
    currency: str = "GHS"
    total_amount: float = 0.0
    amount_paid: float = 0.0
    #: What is still held against this booking. The figure the resolution
    #: actually moves, so it is shown rather than recomputed by the client.
    amount_held: float = 0.0
    scheduled_start_at: datetime | None = None
    work_completed_at: datetime | None = None
    earnings_released_at: datetime | None = None


class ServiceReviewWrite(BaseModel):
    rating: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=2000)


class ServiceReviewRead(BaseModel):
    """The author's own copy, returned when they post a review.

    Carries no reviewer name because the reviewer is the person reading it.
    The public listing shape is `ServiceReviewPublicRead`.
    """

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    rating: int
    comment: str | None = None
    provider_response: str | None = None
    created_at: datetime


# --------------------------------------------------------------------------
# Quotations
# --------------------------------------------------------------------------

class QuotationRequestWrite(BaseModel):
    """A customer describing a job. No price — that is what they are asking."""

    brief: Words = Field(min_length=10, max_length=4000)
    preferred_date: date | None = None
    location_mode: str | None = None
    location_city: str | None = Field(default=None, max_length=120)
    #: Optional, and deliberately not a cap on the quote. A provider who knows
    #: the budget can propose the job that fits it instead of guessing high.
    budget_amount: float | None = Field(default=None, ge=0, le=MAX_AMOUNT)
    #: The tier the customer was looking at when they asked. "Like your
    #: Standard but for two rooms" is the commonest shape of enquiry there is.
    package_id: uuid.UUID | None = None

    @field_validator("location_mode")
    @classmethod
    def known_location_mode(cls, value: str | None) -> str | None:
        if value is not None and value not in LOCATION_MODES:
            raise ValueError("Unknown location option.")
        return value


class QuotationSendWrite(BaseModel):
    """The provider's answer. The one price a human legitimately sets."""

    # Capped at what the payment row can hold. Without it a typo-sized quote was accepted,
    # became a booking, and crashed checkout with a 500 -- see MAX_AMOUNT.
    # And above zero: a GHS 0 quote became a booking that could never be paid
    # or confirmed and held its slot for good (BIZ-033).
    # PriceIn: Decimal-parsed, more than 2 dp refused with 422 -- 0.001 was
    # rounded to 0.00 after the > 0 check and could never be accepted (BIZ-043).
    amount: PriceIn = Field(gt=0, le=MAX_AMOUNT)
    message: str | None = Field(default=None, max_length=2000)
    estimated_duration_minutes: int | None = Field(default=None, gt=0, le=60 * 24 * 60)
    validity_days: int | None = Field(default=None, ge=1, le=90)


class QuotationAcceptWrite(BaseModel):
    #: The price on the accepting side's screen. Refused if it has moved since.
    amount: float | None = None
    start_at: datetime | None = None
    location_address: str | None = Field(default=None, max_length=500)
    customer_note: str | None = Field(default=None, max_length=2000)


class QuotationOfferRead(BaseModel):
    """One bid in the thread, as either side reads it back."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    actor_role: str
    amount: float
    currency: str
    message: str | None = None
    estimated_duration_minutes: int | None = None
    #: pending | accepted | rejected | withdrawn | superseded
    status: str
    created_at: datetime


class QuotationOfferWrite(BaseModel):
    """A counter, from whichever side is sending it.

    No `actor_role`: the server knows who is asking, and letting a client
    name its own side is how a customer posts an offer as the provider.
    """

    amount: PriceIn = Field(gt=0, le=MAX_AMOUNT)  # 2 dp at most (BIZ-043)
    message: str | None = Field(default=None, max_length=1000)
    estimated_duration_minutes: int | None = Field(default=None, gt=0, le=60 * 24 * 60)


class QuotationAttachmentRead(BaseModel):
    """One file on a quotation thread, as either side reads it back."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    actor_role: str
    file_url: str
    #: image | file — what to render versus what to offer as a download.
    file_kind: str
    file_name: str | None = None
    caption: str | None = None
    created_at: datetime


class QuotationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    reference: str
    service_id: str
    store_id: str
    status: str
    customer_brief: str
    preferred_date: date | None = None
    location_mode: str | None = None
    location_city: str | None = None
    quoted_amount: float | None = None
    budget_amount: float | None = None
    package_id: uuid.UUID | None = None
    #: Who is asking, and which tier they started from. The provider's queue
    #: showed a brief with neither, so three enquiries were indistinguishable.
    service_title: str | None = None
    customer_name: str | None = None
    package_title: str | None = None
    currency: str
    provider_message: str | None = None
    estimated_duration_minutes: int | None = None
    expires_at: datetime | None = None
    booking_id: uuid.UUID | None = None
    created_at: datetime
    #: The whole back-and-forth, oldest first, superseded offers included.
    offers: list[QuotationOfferRead] = []
    #: Photographs and documents from either side, oldest first. Usually the
    #: pictures of the job the price is being argued over.
    attachments: list[QuotationAttachmentRead] = []
    #: Whether *this* reader may accept what is currently on the table.
    #: Computed per-request because it depends on which side is asking --
    #: nobody accepts their own offer.
    can_accept: bool = False
