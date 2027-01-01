"""Courier-facing request/response shapes.

Two read models for a delivery on purpose:

`DeliveryOfferRead` is what an online rider sees for work they have *not* taken.
It carries the drop-off **area** and no customer identity, no phone, no street
address and no order value. A rider deciding whether to take a job needs to know
where it goes and how long they have; what the customer spent and where exactly
they live is not part of that decision, and handing it to every rider in the
pool is a data leak with no upside.

`DeliveryRead` is what the one rider holding the delivery sees, and it adds the
full address and coordinates. The split is enforced by which serializer the
endpoint uses, not by what the client chooses to render.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.place_name import clean_place_name
from app.schemas.money import OptionalPriceOut, PriceIn, PriceOut


class CourierProfileCreate(BaseModel):
    vehicle_type: str = Field(min_length=1, max_length=20)
    plate_number: str | None = Field(default=None, max_length=30)


class CourierProfileRead(BaseModel):
    id: uuid.UUID
    vendor_id: str | None
    vehicle_type: str
    plate_number: str | None
    is_online: bool
    rating: float | None
    total_deliveries: int
    #: 'active' | 'suspended'. A suspended rider sees why in suspended_reason.
    status: str = "active"
    suspended_reason: str | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CourierStatusUpdate(BaseModel):
    is_online: bool


class CourierLocationUpdate(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    #: Degrees from north, 0 to 360.
    heading: float | None = None
    #: Metres a second.
    speed: float | None = None
    #: Metres.
    accuracy: float | None = None
    #: When the phone took the reading; now, if it doesn't say.
    recorded_at: datetime | None = None

    @field_validator("heading", "speed", "accuracy")
    @classmethod
    def _unknown_is_none(cls, value: float | None) -> float | None:
        # Phones send -1 (or NaN) when standing still or unsure. That must
        # not cost the rider the position itself.
        return value if value is not None and 0 <= value < 100_000 else None

    @field_validator("heading")
    @classmethod
    def _full_turn(cls, value: float | None) -> float | None:
        return None if value is None else value % 360


class OfferStopRead(BaseModel):
    name: str | None
    item_count: int


class DeliveryOfferRead(BaseModel):
    """Pre-claim. Deliberately thin."""

    id: uuid.UUID
    delivery_id: uuid.UUID | None
    order_number: str
    vendor_id: str | None
    pickup_name: str | None
    pickup_area: str | None
    #: The shop's map pin. Shops are public; the customer's pin is never here.
    pickup_latitude: float | None = None
    pickup_longitude: float | None = None
    dropoff_area: str | None
    item_count: int
    #: What this run pays the rider, frozen when the delivery was created.
    rider_pay_amount: OptionalPriceOut = None
    distance_km: float | None = None
    #: Set on a very long trip: the pay counts only this many of its kilometres.
    #: Said before they accept, so a rider can turn it down.
    paid_km: float | None = None
    #: The shop picked this rider; nobody else is being asked.
    asked_for_you: bool = False
    #: The shops to collect from, in order. One for an ordinary delivery.
    stops: list[OfferStopRead] = []
    needs_car: bool = False
    status: str
    sla_deadline: datetime
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class RiderPickupRead(BaseModel):
    name: str | None
    address: str | None
    lat: float | None
    lng: float | None
    #: The shop's phone, so the rider can call ahead.
    phone: str | None


class RiderDropoffRead(BaseModel):
    """`area` always; the rest only once the rider has collected the parcel."""

    area: str | None
    address: str | None = None
    lat: float | None = None
    lng: float | None = None
    customer_first_name: str | None = None
    customer_phone: str | None = None
    instructions: str | None = None


class RiderPackageRead(BaseModel):
    item_count: int
    #: small | medium | large -- from the item count until items carry sizes.
    size_hint: str
    #: To count at the counter: [{title, quantity, detail}].
    items: list[dict] = []


class TripPartRead(BaseModel):
    """One package at a stop, for acting on it alone."""

    delivery_id: uuid.UUID
    number: int
    shop: str | None
    #: What the shop knows it by. One stop can hold several orders.
    order_number: str | None = None


class TripStopRead(BaseModel):
    kind: Literal["shop", "door"]
    #: Open this delivery to act on the stop.
    delivery_id: uuid.UUID
    name: str | None
    area: str | None
    latitude: float | None = None
    longitude: float | None = None
    #: The numbers written on the packages here.
    packages: list[int]
    parts: list[TripPartRead] = []
    item_count: int
    #: next | todo | done | retry (nobody home, try again last) | failed
    state: str
    #: What the packages handed over here have paid so far.
    earned: float = 0


class TripRead(BaseModel):
    id: uuid.UUID
    kind: Literal["combined", "day"]
    status: str
    rider_pay_amount: OptionalPriceOut = None
    distance_km: float | None = None
    stops: list[TripStopRead]
    earned: float = 0
    done: int
    total: int


class RiderStepRead(BaseModel):
    index: int
    label: str


class CodeAttemptsLeftRead(BaseModel):
    pickup: int
    #: Null until the parcel is collected (no drop-off code exists before).
    dropoff: int | None


class DeliveryRead(BaseModel):
    """Post-claim, and only for the rider who holds it.

    The flat address/customer fields are null until the parcel is picked up,
    exactly like `dropoff` -- the rider needs the shop first, the customer
    only once they are carrying the order."""

    id: uuid.UUID
    order_id: uuid.UUID
    order_number: str
    status: str
    vendor_id: str | None
    pickup_name: str | None
    pickup_address: str | None
    pickup_latitude: float | None
    pickup_longitude: float | None
    dropoff_area: str | None
    dropoff_address: str | None
    dropoff_latitude: float | None
    dropoff_longitude: float | None
    customer_name: str | None
    delivery_instructions: str | None
    item_count: int
    attempt_count: int
    failure_reason: str | None
    rider_pay_amount: OptionalPriceOut = None
    #: What the rider gets for bringing it back when the customer wasn't there.
    #: Null when nothing is due: a shop's own rider, no pay set, or the rider's side.
    failed_trip_pay: OptionalPriceOut = None
    #: Already paid beside rider_pay_amount: waiting at the shop, or a trip called off there.
    extra_pay: PriceOut = 0
    #: ODOS looks at this trip before paying it: the phone wasn't seen at the address.
    failed_trip_pay_checked: bool = False
    distance_km: float | None = None
    fleet: str = "odos"
    #: How the rider came to have it: "offer" (went out to riders and they took
    #: it), "asked" (the shop picked them and they said yes), "day" (on a run they
    #: booked and took), "shop" or "odos" (given to them outright by either).
    came_by: str | None = None
    #: When it ended, however it ended. Null while it is still running.
    finished_at: datetime | None = None
    offered_at: datetime | None
    accepted_at: datetime | None
    arrived_at_pickup_at: datetime | None
    picked_up_at: datetime | None
    arrived_at_customer_at: datetime | None
    delivered_at: datetime | None
    created_at: datetime
    # --- Stage 2: everything the rider's screens need, in one place --------
    pickup: RiderPickupRead | None = None
    dropoff: RiderDropoffRead | None = None
    package: RiderPackageRead | None = None
    step: RiderStepRead | None = None
    #: Wrong-code tries left. Never the codes themselves.
    code_attempts_left: CodeAttemptsLeftRead | None = None
    #: What the rider may do next: intent names (start_pickup, ...) plus
    #: verify_pickup, verify_dropoff and dropoff_photo.
    allowed_intents: list[str] = []
    #: Set when this is one stop of several. Null for an ordinary delivery.
    trip: TripRead | None = None
    receiver_name: str | None = None
    #: How a rider before them found the door.
    place_note: str | None = None
    #: Standing at the shop since; paid for after ten minutes.
    waiting_since: datetime | None = None
    can_leave_behind: bool = False
    can_rate_shop: bool = False

    model_config = ConfigDict(from_attributes=True)


class DeliveryEventRead(BaseModel):
    event: str
    from_status: str | None
    to_status: str | None
    actor_type: str
    occurred_at: datetime

    model_config = ConfigDict(from_attributes=True)


class DeliveryTimelineRead(BaseModel):
    delivery: DeliveryRead
    events: list[DeliveryEventRead]


class DeliveryIntentRequest(BaseModel):
    """Body for the transition endpoints. `reason` is only read by the intents
    that record one (failures, customer-unavailable, release)."""

    reason: str | None = Field(default=None, max_length=160)
    note: str | None = Field(default=None, max_length=500)
    #: fail_delivery: the shopper refused this one package and takes the rest.
    only_this: bool = False


# --------------------------------------------------------------------------
# Rider applications
# --------------------------------------------------------------------------


def _strip(value):
    return value.strip() if isinstance(value, str) else value


def _blank_to_none(value):
    value = _strip(value)
    return value or None


class CourierApplicationCreate(BaseModel):
    full_name: str = Field(min_length=2, max_length=160)
    phone_number: str = Field(min_length=9, max_length=30)
    vehicle_type: str = Field(min_length=1, max_length=20)
    plate_number: str | None = Field(default=None, max_length=30)
    ghana_card_number: str | None = Field(default=None, max_length=60)
    id_document_url: str | None = Field(default=None, max_length=500)
    licence_number: str | None = Field(default=None, max_length=60)
    licence_document_url: str | None = Field(default=None, max_length=500)
    licence_expires_at: date | None = None
    vehicle_photo_url: str | None = Field(default=None, max_length=500)
    region: str = Field(min_length=2, max_length=120)
    city: str = Field(min_length=2, max_length=120)
    # Private keys returned by POST /courier/application/documents.
    id_front_document_key: str | None = Field(default=None, max_length=300)
    id_back_document_key: str | None = Field(default=None, max_length=300)
    licence_document_key: str | None = Field(default=None, max_length=300)
    vehicle_document_key: str | None = Field(default=None, max_length=300)
    selfie_document_key: str | None = Field(default=None, max_length=300)

    _strip_required = field_validator("full_name", "region", "city", mode="before")(_strip)
    _blank_optional = field_validator(
        "plate_number",
        "ghana_card_number",
        "id_document_url",
        "licence_number",
        "licence_document_url",
        "vehicle_photo_url",
        "id_front_document_key",
        "id_back_document_key",
        "licence_document_key",
        "vehicle_document_key",
        "selfie_document_key",
        mode="before",
    )(_blank_to_none)

    @field_validator("city")
    @classmethod
    def _town_is_a_name(cls, value: str) -> str:
        return clean_place_name(value)

    @field_validator("id_document_url", "licence_document_url", "vehicle_photo_url")
    @classmethod
    def _https_only(cls, value: str | None) -> str | None:
        # Stored and later opened by an admin: only links the upload service
        # issues, never javascript: or data: URLs.
        if value is not None and not value.startswith("https://"):
            raise ValueError("Upload the document first and send its link.")
        return value


class NamedRef(BaseModel):
    id: str
    name: str


class CourierApplicationRead(BaseModel):
    id: uuid.UUID
    status: str
    full_name: str
    phone_number: str
    vehicle_type: str
    plate_number: str | None
    region: str
    city: str
    licence_expires_at: date | None
    rejection_reason: str | None
    submitted_at: datetime
    reviewed_at: datetime | None
    vendor: NamedRef | None
    #: The shop that invited this phone number, until the applicant answers.
    invited_by: NamedRef | None = None
    #: Document kinds on file (id_front, id_back, licence, vehicle, selfie).
    documents: list[str] = []


# --------------------------------------------------------------------------
# Stage 2: documents, handover codes, offers, earnings, wallet, home
# --------------------------------------------------------------------------

DocumentKind = Literal["id_front", "id_back", "licence", "vehicle", "selfie"]
DOCUMENT_KINDS: tuple[str, ...] = ("id_front", "id_back", "licence", "vehicle", "selfie")


class InviteAnswer(BaseModel):
    accept: bool


class CourierDocumentRead(BaseModel):
    key: str
    kind: str


class HandoverCodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=12)


class OfferDeclineRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=160)


class OfferDeclineRead(BaseModel):
    offer_id: uuid.UUID
    declined: bool = True


class EarningsPoint(BaseModel):
    date: date
    amount: PriceOut
    deliveries: int


class WalletSummary(BaseModel):
    balance: PriceOut
    withdrawable: PriceOut
    pending_withdrawals: PriceOut
    #: Smallest amount a withdrawal can be, so the app can say so up front.
    minimum_withdrawal: PriceOut


class CourierEarningsRead(BaseModel):
    period: str
    from_: date = Field(serialization_alias="from")
    to: date
    total: PriceOut
    delivery_pay: PriceOut
    bonus: PriceOut
    tips: PriceOut
    deliveries: int
    online_minutes: int | None
    series: list[EarningsPoint]
    wallet: WalletSummary
    next_payout_note: str | None

    model_config = ConfigDict(populate_by_name=True)


class CourierWalletTransactionRead(BaseModel):
    id: uuid.UUID
    kind: str
    amount: PriceOut
    delivery_id: uuid.UUID | None
    #: One order from two shops is paid in two parts, alike but for this.
    shop: str | None = None
    note: str | None
    created_at: datetime


class CourierWalletTransactionPage(BaseModel):
    items: list[CourierWalletTransactionRead]
    has_more: bool


MomoNetwork = Literal["mtn", "telecel", "airteltigo"]


class CourierWithdrawalCreate(BaseModel):
    amount: PriceIn
    momo_number: str = Field(min_length=9, max_length=20)
    network: MomoNetwork


class CourierWithdrawalRead(BaseModel):
    id: uuid.UUID
    status: str
    amount: PriceOut
    network: str | None
    momo_number_masked: str
    account_name: str
    admin_note: str | None
    reference: str | None
    reviewed_at: datetime | None
    paid_at: datetime | None
    created_at: datetime


class CourierWithdrawalPage(BaseModel):
    items: list[CourierWithdrawalRead]
    has_more: bool


class HomeToday(BaseModel):
    earnings: PriceOut
    deliveries: int
    online_minutes: int | None


class HomeNotice(BaseModel):
    kind: str
    text: str
    action: str | None


class RunOfferRead(BaseModel):
    """A day's run waiting for this rider's yes or no. Doors are areas only."""

    trip: TripRead
    area: str
    respond_by: datetime | None
    orders: int
    shops: int
    pay_breakdown: dict | None


class RiderLevel(BaseModel):
    #: new | trusted | star
    level: str
    next_level: str | None
    deliveries_to_next: int | None
    #: The most in goods they may carry on one run, in GH₵.
    goods_limit: float


class HelpRead(BaseModel):
    """A breakdown being sorted out, seen by either rider."""

    id: uuid.UUID
    #: waiting (mine broke down) | helping (I'm taking over)
    role: str
    other_name: str | None
    other_phone: str | None
    #: Read this out to the rider who comes. Only the waiting rider gets it.
    code: str | None
    latitude: float | None
    longitude: float | None


class CourierHomeRead(BaseModel):
    is_online: bool
    today: HomeToday
    rating: float | None
    active_delivery_id: uuid.UUID | None
    open_offers_count: int
    notices: list[HomeNotice]
    #: Already accepted, starting after the one in hand: the shop's name.
    next_job: str | None = None
    #: A day's run is waiting for an answer (GET /courier/days/run).
    run_waiting: bool = False
    help: HelpRead | None = None
    level: RiderLevel | None = None
    heading_home_until: datetime | None = None
    auto_cashout: bool = False
    #: Works only once they have been paid to a MoMo number before.
    can_auto_cashout: bool = False
