"""Admin delivery desk: request and response shapes.

Conventions, matching the rest of the admin API:
* Money is a JSON number in GH₵, rounded to pesewas (app/schemas/money.py's
  compact form: 12.5, 12, 8.75). Rider pay input is parsed with Decimal and
  refused (422) beyond 2 dp.
* Datetimes are ISO-8601 with timezone; `licence_expires_at` is a date.
* Lists are `{items, has_more, total}` paged by `limit`/`offset`
  (app/routes/admin_list_params.py) -- `total` is the full match count.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import BaseModel, BeforeValidator, Field, field_validator

from app.schemas.money import OptionalPriceOut, PriceOut

T = TypeVar("T")

_CENT = Decimal("0.01")
MAX_RIDER_RATE = Decimal("10000")


def _parse_rate(value: object) -> float | None:
    """A non-negative GH₵ amount with at most 2 dp. Zero is allowed (a zone
    can pay nothing per km, or have no busy bonus)."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Enter an amount in cedis, for example 8 or 8.50.")
    text = repr(value) if isinstance(value, float) else str(value).strip()
    if text == "":
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("Enter an amount in cedis, for example 8 or 8.50.") from exc
    if not amount.is_finite() or amount < 0:
        raise ValueError("The amount can't be negative.")
    if amount > MAX_RIDER_RATE:
        raise ValueError(f"The amount can be at most GH₵{MAX_RIDER_RATE:,.2f}.")
    if amount != amount.quantize(_CENT):
        raise ValueError("Amounts can have at most two decimal places (pesewas).")
    return float(amount)


RateIn = Annotated[float, BeforeValidator(_parse_rate)]
OptionalRateIn = Annotated[float | None, BeforeValidator(_parse_rate)]


class AdminDeliveryPage(BaseModel, Generic[T]):
    items: list[T]
    has_more: bool
    total: int


class Ref(BaseModel):
    id: str
    name: str


class RiderRef(BaseModel):
    courier_id: uuid.UUID
    full_name: str | None
    phone_number: str | None


# --------------------------------------------------------------------------
# Overview
# --------------------------------------------------------------------------


class RidersOnline(BaseModel):
    odos: int
    vendor: int


class DeliveryOverview(BaseModel):
    awaiting_rider: int
    in_progress: int
    delivered_today: int
    failed_today: int
    riders_online: RidersOnline
    pending_applications: int
    #: Minutes from delivery created to picked up, for pickups today. Null if none.
    avg_minutes_to_pickup_today: float | None
    #: Share (0..1) of deliveries completed in the last 7 days that were on time.
    on_time_rate_7d: float | None
    late_now: int
    #: Delivered ODOS runs with no frozen rider pay (no zone priced them), so
    #: the rider was not credited. Shown as a tile when > 0.
    pay_missing_count: int = 0
    #: Rider payout requests waiting for a decision (Rider payouts badge).
    pending_rider_payouts: int = 0


# --------------------------------------------------------------------------
# Deliveries
# --------------------------------------------------------------------------


class DeliveryListItem(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    order_number: str | None
    status: str
    fleet: str
    store: Ref | None
    rider: RiderRef | None
    zone: Ref | None
    dropoff_area: str | None
    distance_km: float | None
    rider_pay_amount: OptionalPriceOut = None
    #: Set when it is one of several packages a rider carries together.
    trip_id: uuid.UUID | None = None
    trip_kind: str | None = None
    created_at: datetime
    accepted_at: datetime | None
    picked_up_at: datetime | None
    delivered_at: datetime | None
    is_late: bool


class DeliveryEventItem(BaseModel):
    id: uuid.UUID
    kind: str
    from_status: str | None
    to_status: str | None
    actor_role: str
    actor_name: str | None
    note: str | None
    created_at: datetime


class DeliveryOfferItem(BaseModel):
    id: uuid.UUID
    #: How many riders were asked; null when it was open to all of them.
    asked: int | None = None
    #: auto | shop (the shop asked for one rider)
    requested_by: str = "auto"
    status: str
    vendor_id: str | None
    created_at: datetime
    sla_deadline: datetime
    claimed_at: datetime | None
    claimed_by_courier_id: uuid.UUID | None
    closed_reason: str | None


class CodeProof(BaseModel):
    attempts_left: int
    #: Wrong tries so far (5 locks the code).
    failed_attempts: int
    locked: bool
    locked_at: datetime | None


class DropoffCodeProof(CodeProof):
    attempt_number: int


class DeliveryProof(BaseModel):
    pickup_verified_at: datetime | None
    dropoff_verified_at: datetime | None
    #: True when the rider left a photo because the customer couldn't be
    #: reached; fetch it from /deliveries/{id}/dropoff-photo (delivery.view_proof).
    dropoff_photo_available: bool
    dropoff_photo_at: datetime | None
    pickup_code: CodeProof
    #: Null until the parcel is collected (no drop-off code exists before).
    dropoff_code: DropoffCodeProof | None


class DeliverySettlement(BaseModel):
    #: odos riders are paid into their ODOS wallet; vendor riders by the shop.
    paid_by: Literal["odos", "vendor"]
    rider_credited: bool
    credited_amount: OptionalPriceOut = None
    credited_at: datetime | None
    #: Delivered by an ODOS rider with no frozen pay: not credited.
    pay_missing: bool
    #: Pay for a failed trip: null | pending | paid | refused.
    failed_trip_review: str | None = None
    failed_trip_amount: OptionalPriceOut = None
    #: How far the phone was from the customer's pin on "I've arrived".
    arrival_distance_m: int | None = None


class DeliveryDetail(DeliveryListItem):
    pickup_name: str | None
    pickup_address: str | None
    pickup_latitude: float | None
    pickup_longitude: float | None
    #: Null unless the admin holds delivery.view_proof or
    #: orders.view_customer_details (customer_details_visible says which).
    dropoff_address: str | None
    dropoff_latitude: float | None
    dropoff_longitude: float | None
    customer_name: str | None
    customer_phone: str | None
    customer_details_visible: bool
    rider_pay_breakdown: dict | None
    failure_reason: str | None
    failure_note: str | None
    attempt_count: int
    events: list[DeliveryEventItem]
    offers: list[DeliveryOfferItem]
    #: assign | unassign | cancel | reset_pickup_code | reset_dropoff_code |
    #: confirm_return | report_lost | review_trip_pay
    allowed_actions: list[str]
    proof: DeliveryProof | None = None
    settlement: DeliverySettlement | None = None


class TripPackage(BaseModel):
    delivery_id: uuid.UUID
    order_number: str | None
    shop: str | None
    area: str | None
    status: str
    pickup_stop: int
    dropoff_stop: int


class TripItem(BaseModel):
    id: uuid.UUID
    #: combined (one order, several shops) | day (a rider's day)
    kind: str
    status: str
    zone: Ref | None
    rider: RiderRef | None
    run_date: date | None
    respond_by: datetime | None
    distance_km: float | None
    rider_pay_amount: OptionalPriceOut = None
    created_at: datetime
    packages: list[TripPackage]


class DayBookingItem(BaseModel):
    id: uuid.UUID
    run_date: date
    status: str
    zone: Ref | None
    rider: RiderRef


class TripBoard(BaseModel):
    trips: list[TripItem]
    bookings: list[DayBookingItem]
    #: Paid day orders by area and day, before the runs are drawn up.
    waiting: list[dict]


class RiderAlertItem(BaseModel):
    id: uuid.UUID
    kind: Literal["danger", "breakdown"]
    status: str
    rider: RiderRef
    delivery_id: uuid.UUID | None
    note: str | None
    latitude: float | None
    longitude: float | None
    rescuer: RiderRef | None
    created_at: datetime
    closed_at: datetime | None


class RescueRequest(BaseModel):
    courier_id: uuid.UUID


class ResetCodeRequest(BaseModel):
    which: Literal["pickup", "dropoff"]


class AssignRequest(BaseModel):
    courier_id: uuid.UUID
    note: str | None = Field(default=None, max_length=500)


class ConfirmReturnRequest(BaseModel):
    """Who at the shop said they have it. Confirming can pay the rider and lets
    the shopper be refunded, so it is never done on the rider's word."""

    note: str = Field(min_length=3, max_length=255)

    @field_validator("note", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value


class TripPayDecision(BaseModel):
    pay: bool
    note: str | None = Field(default=None, max_length=255)


class RiderCandidate(BaseModel):
    courier_id: uuid.UUID
    full_name: str | None
    phone_number: str | None
    fleet: str
    vehicle_type: str
    #: Road distance and time to the shop. Null when their position isn't known.
    distance_km: float | None
    minutes_away: int | None
    #: Their vehicle suits a trip this long.
    suited: bool
    #: Turned this delivery down, or handed it back.
    declined: bool
    rating: float | None
    total_deliveries: int
    recommended: bool = False


class RiderCandidates(BaseModel):
    #: Free, online riders, best first.
    items: list[RiderCandidate]


class ReasonRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=255)

    @field_validator("reason", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value


class ReportLostRequest(ReasonRequest):
    suspend_rider: bool = True
    #: Repay the shop for the sale. Only means something for an ODOS rider.
    pay_shop: bool = True


# --------------------------------------------------------------------------
# Riders
# --------------------------------------------------------------------------


class RiderListItem(BaseModel):
    courier_id: uuid.UUID
    user_id: uuid.UUID
    full_name: str | None
    phone_number: str | None
    fleet: str
    vendor: Ref | None
    vehicle_type: str
    plate_number: str | None
    status: str
    is_online: bool
    location_updated_at: datetime | None
    current_latitude: float | None
    current_longitude: float | None
    total_deliveries: int
    rating: float | None
    active_delivery_id: uuid.UUID | None
    joined_at: datetime


class RiderStats(BaseModel):
    delivered: int
    failed: int
    cancelled: int
    on_time_rate: float | None
    #: Minutes from accepting to picking up.
    avg_minutes_to_pickup: float | None
    #: Sum of frozen rider pay on deliveries completed in the window.
    earnings: PriceOut


class RiderDetail(RiderListItem):
    stats_30d: RiderStats
    suspended_reason: str | None
    suspended_at: datetime | None
    licence_expires_at: date | None
    application_id: uuid.UUID | None
    recent_deliveries: list[DeliveryListItem]


# --------------------------------------------------------------------------
# Applications
# --------------------------------------------------------------------------


class ApplicationListItem(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    full_name: str
    phone_number: str
    vehicle_type: str
    region: str
    city: str
    status: str
    submitted_at: datetime
    vendor: Ref | None


class ApplicationMatch(BaseModel):
    """Another rider account with one of the same details."""

    application_id: uuid.UUID
    full_name: str
    status: str
    #: Which details: phone | ghana_card | licence | plate
    same: list[str]


class ApplicationDetail(ApplicationListItem):
    plate_number: str | None
    ghana_card_number: str | None
    licence_number: str | None
    licence_expires_at: date | None
    #: Document links are null unless the admin holds delivery.manage_personnel.
    id_document_url: str | None
    licence_document_url: str | None
    vehicle_photo_url: str | None
    documents_visible: bool
    invite_id: uuid.UUID | None
    rejection_reason: str | None
    reviewed_at: datetime | None
    reviewed_by_name: str | None
    #: The rider profile created on approval, if any.
    courier_id: uuid.UUID | None
    #: Private documents on file, by kind (id_front, id_back, licence, vehicle,
    #: selfie). Stream one from /applications/{id}/documents/{kind}
    #: (delivery.manage_personnel). Empty unless documents_visible.
    documents: list[str] = []
    #: Other accounts with the same phone, card, licence or plate: someone rejected
    #: or suspended may be trying again.
    matches: list[ApplicationMatch] = []


# --------------------------------------------------------------------------
# Vendor fleets
# --------------------------------------------------------------------------


class VendorFleetItem(BaseModel):
    store_id: str
    store_name: str
    delivery_mode: str
    hybrid_fallback_minutes: int
    odos_delivery_since: datetime | None
    rider_count: int
    riders_online: int
    deliveries_30d: int
    city: str | None


class VendorFleetUpdate(BaseModel):
    delivery_mode: Literal["own", "odos", "hybrid"] | None = None
    hybrid_fallback_minutes: int | None = Field(default=None, ge=2, le=120)


# --------------------------------------------------------------------------
# Zones
# --------------------------------------------------------------------------


class ZoneRead(BaseModel):
    id: uuid.UUID
    name: str
    region: str | None
    city: str | None
    center_latitude: float
    center_longitude: float
    radius_km: float
    is_active: bool
    is_default: bool
    rider_base_pay: PriceOut
    rider_per_km: PriceOut
    rider_min_pay: PriceOut
    busy_bonus: PriceOut
    busy_active: bool
    extra_shop_pay: PriceOut
    day_runs_enabled: bool
    day_start_pay: PriceOut
    day_per_order: PriceOut
    day_min_pay: PriceOut
    day_min_orders: int
    fast_paused: bool
    pause_reason: str | None
    #: Active riders whose approved application is for this zone's city.
    active_rider_count: int
    created_at: datetime
    updated_at: datetime


class _ZoneFields(BaseModel):
    @field_validator("name", "region", "city", "pause_reason", mode="before", check_fields=False)
    @classmethod
    def _strip(cls, value):
        if isinstance(value, str):
            value = value.strip()
            return value or None
        return value


class ZoneCreate(_ZoneFields):
    name: str = Field(min_length=2, max_length=80)
    region: str | None = Field(default=None, max_length=120)
    city: str | None = Field(default=None, max_length=120)
    center_latitude: float = Field(ge=-90, le=90)
    center_longitude: float = Field(ge=-180, le=180)
    radius_km: float = Field(gt=0, le=500)
    is_active: bool = True
    is_default: bool = False
    rider_base_pay: RateIn
    rider_per_km: RateIn
    rider_min_pay: RateIn
    busy_bonus: RateIn = 0
    busy_active: bool = False
    extra_shop_pay: RateIn = 3
    day_runs_enabled: bool = True
    day_start_pay: RateIn = 20
    day_per_order: RateIn = 5
    day_min_pay: RateIn = 70
    day_min_orders: int = Field(default=4, ge=1, le=14)
    fast_paused: bool = False
    pause_reason: str | None = Field(default=None, max_length=160)


class ZoneUpdate(_ZoneFields):
    name: str | None = Field(default=None, min_length=2, max_length=80)
    region: str | None = Field(default=None, max_length=120)
    city: str | None = Field(default=None, max_length=120)
    center_latitude: float | None = Field(default=None, ge=-90, le=90)
    center_longitude: float | None = Field(default=None, ge=-180, le=180)
    radius_km: float | None = Field(default=None, gt=0, le=500)
    is_active: bool | None = None
    is_default: bool | None = None
    rider_base_pay: OptionalRateIn = None
    rider_per_km: OptionalRateIn = None
    rider_min_pay: OptionalRateIn = None
    busy_bonus: OptionalRateIn = None
    busy_active: bool | None = None
    extra_shop_pay: OptionalRateIn = None
    day_runs_enabled: bool | None = None
    day_start_pay: OptionalRateIn = None
    day_per_order: OptionalRateIn = None
    day_min_pay: OptionalRateIn = None
    day_min_orders: int | None = Field(default=None, ge=1, le=14)
    fast_paused: bool | None = None
    pause_reason: str | None = Field(default=None, max_length=160)


class QuoteRequest(BaseModel):
    pickup_latitude: float = Field(ge=-90, le=90)
    pickup_longitude: float = Field(ge=-180, le=180)
    dropoff_latitude: float = Field(ge=-90, le=90)
    dropoff_longitude: float = Field(ge=-180, le=180)


class QuoteRead(BaseModel):
    zone: Ref | None
    distance_km: float | None
    rider_pay_amount: OptionalPriceOut = None
    rider_pay_breakdown: dict | None


# --------------------------------------------------------------------------
# Rider payouts
# --------------------------------------------------------------------------


class RiderPayoutWallet(BaseModel):
    available_balance: PriceOut
    pending_withdrawal_balance: PriceOut
    lifetime_earnings: PriceOut
    total_withdrawn: PriceOut


class RiderPayoutItem(BaseModel):
    id: uuid.UUID
    #: pending | approved | paid | rejected
    status: str
    amount: PriceOut
    currency: str
    rider: RiderRef
    #: Set when the rider is suspended: look into it before sending money.
    rider_suspended_reason: str | None = None
    #: mtn | telecel | airteltigo
    network: str | None
    account_name: str
    momo_number_masked: str
    #: The full MoMo number, only for admins holding payouts.process (they
    #: send the money by hand).
    momo_number: str | None
    admin_note: str | None
    reference: str | None
    paid_from_ending: str | None = None
    #: Whether the administrator reading this is the one who pays it.
    you_pay: bool = False
    reviewed_by_name: str | None
    reviewed_at: datetime | None
    paid_at: datetime | None
    created_at: datetime
    updated_at: datetime
    wallet: RiderPayoutWallet


class PayoutApproveRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)


class PayoutPaidRequest(BaseModel):
    reference: str = Field(min_length=3, max_length=120)

    @field_validator("reference", mode="before")
    @classmethod
    def _strip(cls, value):
        return value.strip() if isinstance(value, str) else value
