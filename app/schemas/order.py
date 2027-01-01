import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.address_words import clean_gps_code, fill_street
from app.core.ghana_regions import require_ghana_region, require_pin_in_ghana
from app.core.place_name import refuse_link
from app.services.image_host_policy import validate_image_url

#: Far more than anyone buys at once. Every line is priced against every promotion.
MAX_CART_LINES = 100


class OrderItemCreate(BaseModel):
    product_id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=255)
    category: str | None = Field(default=None, max_length=120)
    image_url: str | None = Field(default=None, max_length=500)
    image_key: str | None = Field(default=None, max_length=100)
    quantity: int = Field(ge=1, le=99)
    unit_price: float = Field(ge=0)
    selected_color: str | None = Field(default=None, max_length=60)
    selected_size: str | None = Field(default=None, max_length=60)

    @field_validator(
        "product_id",
        "title",
        "category",
        "image_url",
        "image_key",
        "selected_color",
        "selected_size",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned_value = value.strip()
        return cleaned_value or None


class OrderCreate(BaseModel):
    source: Literal["buy_now", "cart"] = "buy_now"
    items: list[OrderItemCreate] = Field(min_length=1, max_length=MAX_CART_LINES)
    subtotal_amount: float = Field(ge=0)
    shipping_amount: float = Field(default=0, ge=0)
    delivery_method: Literal["economy", "express", "same_day", "collect"] = "economy"
    #: Must match the quote the shopper was shown (DeliveryQuoteRequest.pricing).
    delivery_pricing: Literal["flat", "distance"] = "flat"
    discount_amount: float = Field(default=0, ge=0)
    total_amount: float = Field(ge=0)
    voucher_code: str | None = Field(default=None, min_length=2, max_length=40)

    address_full_name: str = Field(min_length=1, max_length=120)
    address_phone: str = Field(min_length=1, max_length=30)
    address_street: str = Field(min_length=1, max_length=255)
    address_city: str = Field(min_length=1, max_length=120)
    address_region: str = Field(min_length=1, max_length=120)
    #: What it is near stands in for the street when there isn't one.
    address_landmark: str | None = Field(default=None, max_length=255)
    address_house_number: str | None = Field(default=None, max_length=40)
    address_area: str | None = Field(default=None, max_length=120)
    address_gps_code: str | None = Field(default=None, max_length=32)
    delivery_instructions: str | None = Field(default=None, max_length=280)
    #: Where the shopper put the pin. Optional: a written address is enough.
    address_latitude: float | None = None
    address_longitude: float | None = None

    payment_type: str = Field(min_length=1, max_length=30)
    payment_label: str = Field(min_length=1, max_length=120)
    payment_network: str | None = Field(default=None, max_length=60)
    payment_phone: str | None = Field(default=None, max_length=30)
    payment_last4: str | None = Field(default=None, min_length=4, max_length=4)

    @field_validator(
        "address_full_name",
        "address_phone",
        "address_street",
        "address_city",
        "address_region",
        "address_landmark",
        "address_house_number",
        "address_area",
        "address_gps_code",
        "delivery_instructions",
        "payment_type",
        "payment_label",
        "payment_network",
        "payment_phone",
        "payment_last4",
        "voucher_code",
        mode="before",
    )
    @classmethod
    def strip_order_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned_value = value.strip()
        return cleaned_value or None

    @model_validator(mode="before")
    @classmethod
    def use_the_landmark_for_a_street(cls, data: object) -> object:
        return fill_street(data, "address_street", "address_landmark")

    @field_validator("address_city", "address_landmark", "address_house_number", "address_area")
    @classmethod
    def check_place(cls, value: str | None) -> str | None:
        return None if value is None else refuse_link(value)

    @field_validator("address_gps_code")
    @classmethod
    def tidy_gps_code(cls, value: str | None) -> str | None:
        return clean_gps_code(value)

    @field_validator("address_region")
    @classmethod
    def validate_address_region(cls, value: str | None) -> str | None:
        # BIZ-025: one of Ghana's 16 regions, stored under its proper name.
        return require_ghana_region(value)

    @model_validator(mode="after")
    def validate_address_pin(self) -> "OrderCreate":
        if (self.address_latitude is None) != (self.address_longitude is None):
            raise ValueError("Send both the latitude and the longitude of the map pin.")
        if self.address_latitude is not None:
            require_pin_in_ghana(self.address_latitude, self.address_longitude)
        return self


class OrderReceiverUpdate(BaseModel):
    """Someone else will be at the door. Null: the shopper takes it themselves."""

    name: str | None = Field(default=None, max_length=120)

    @field_validator("name")
    @classmethod
    def tidy(cls, value: str | None) -> str | None:
        return " ".join((value or "").split()) or None


class OrderLocationUpdate(BaseModel):
    latitude: float
    longitude: float

    @model_validator(mode="after")
    def validate_pin(self) -> "OrderLocationUpdate":
        require_pin_in_ghana(self.latitude, self.longitude)
        return self


class OrderItemRead(BaseModel):
    id: uuid.UUID
    product_id: str
    title: str
    category: str | None
    image_url: str | None
    image_key: str | None
    quantity: int
    unit_price: float
    line_total: float
    is_returnable: bool
    selected_color: str | None
    selected_size: str | None
    created_at: datetime
    #: Whether a shopper could still buy this product today.
    #:
    #: The line already carries its own snapshot -- title, image, unit price,
    #: variant -- so an order renders correctly whatever happened to the
    #: product afterwards. What the snapshot cannot say is whether the product
    #: is still *reachable*, which is what decides whether its title should be
    #: a link or read "no longer available".
    #:
    #: `None` means this response did not check, and must be read as "link it"
    #: rather than "it is gone". Only `False` is a claim that the product has
    #: become unreachable.
    product_available: bool | None = None

    model_config = ConfigDict(from_attributes=True)


class ReturnRequestCreate(BaseModel):
    order_item_id: uuid.UUID
    request_type: Literal["refund", "exchange", "return"]
    quantity: int = Field(default=1, ge=1, le=99)
    reason: str = Field(min_length=2, max_length=160)
    details: str | None = Field(default=None, max_length=1000)
    evidence_image_urls: list[Annotated[str, AfterValidator(validate_image_url)]] | None = Field(
        default=None, max_length=10
    )

    @field_validator("reason", "details", mode="before")
    @classmethod
    def strip_return_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned_value = value.strip()
        return cleaned_value or None


class ReturnStatusEventRead(BaseModel):
    id: uuid.UUID
    status: str
    actor_role: str
    note: str | None = None
    refund_amount: float | None = None
    occurred_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ReturnRequestRead(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    order_item_id: uuid.UUID
    user_id: uuid.UUID
    request_type: str
    status: str
    quantity: int
    reason: str
    details: str | None
    evidence_image_urls: list[str] | None
    admin_note: str | None
    refund_amount: float | None
    reviewed_by_user_id: uuid.UUID | None
    reviewed_at: datetime | None
    resolved_at: datetime | None
    collected_at: datetime | None = None
    received_at: datetime | None = None
    received_condition_note: str | None = None
    return_waived: bool = False
    created_at: datetime
    updated_at: datetime
    # The same rows for customer, vendor and admin, so a dispute has one
    # account of what happened rather than three.
    timeline: list[ReturnStatusEventRead] = []

    model_config = ConfigDict(from_attributes=True)


class OrderStatusEventRead(BaseModel):
    id: uuid.UUID
    status: str
    actor_role: str
    actor_id: uuid.UUID | None = None
    note: str | None
    event_metadata: dict | None = None
    occurred_at: datetime

    model_config = ConfigDict(from_attributes=True)


class OrderDeliveryRatingUpdate(BaseModel):
    rating: int = Field(ge=1, le=5)


class OrderRescheduleRequest(BaseModel):
    note: str | None = Field(default=None, max_length=280)
    #: Which shop's bag this is about. Omitted means "everything currently out
    #: for delivery", which is what it means on a single-shop order.
    package_id: uuid.UUID | None = None

    @field_validator("note", mode="before")
    @classmethod
    def strip_reschedule_note(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None


class OrderDeliveryProblemRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=40)
    details: str | None = Field(default=None, max_length=500)
    #: Scopes the problem — and the settlement hold it triggers — to one shop.
    package_id: uuid.UUID | None = None

    @field_validator("reason", mode="before")
    @classmethod
    def normalize_reason(cls, value: str) -> str:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("details", mode="before")
    @classmethod
    def strip_details(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None


class ShopperPackageDeliveryRead(BaseModel):
    """An ODOS rider carrying this bag, as the shopper sees it.

    `dropoff_code` is the shopper's own handover code: present only on the
    owner's order, and only from pickup until it has been handed over.
    `rider_phone` only while the rider is heading to them.
    """

    status: str
    step_label: str
    rider_first_name: str | None = None
    vehicle_type: str | None = None
    rider_phone: str | None = None
    dropoff_code: str | None = None
    #: The rider typed it wrong five times. ODOS support makes a new one.
    dropoff_code_locked: bool = False
    eta_minutes: int | None = None


class OrderPackageRead(BaseModel):
    """One vendor's bag, as the customer and vendor apps see it.

    Everything the order-level fields say, but scoped to a single shop — which
    is the only honest way to describe a cart that ships from three of them.
    `item_ids` lets the client group the order's items under their package
    without a second request; ownership is by vendor, exactly as the server
    resolves it.
    """

    id: uuid.UUID
    order_id: uuid.UUID
    vendor_user_id: uuid.UUID | None
    store_id: str | None
    store_name: str | None
    package_number: int
    vendor_status: str
    delivery_status: str
    items_subtotal: float
    discount_share: float
    delivery_fee: float
    #: Zero because the basket cleared this shop's threshold, as opposed to
    #: zero because the shop never charges. The receipt reads differently.
    delivery_fee_waived: bool
    settlement_status: str
    dispatched_at: datetime | None
    delivered_at: datetime | None
    cancelled_at: datetime | None
    cancellation_reason: str | None
    confirmation_method: str | None
    auto_release_at: datetime | None
    delivery_problem_reason: str | None
    delivery_problem_reported_at: datetime | None
    reschedule_requested_at: datetime | None
    reschedule_note: str | None
    dispatch_photo_url: str | None
    departure_notified_at: datetime | None
    tracking_eta: str | None
    created_at: datetime
    updated_at: datetime
    item_ids: list[uuid.UUID] = []
    #: Packages with the same number come in one visit, with one code.
    trip_group: int | None = None
    ready_by: datetime | None = None
    #: The shopper's code when the shop hands it over itself, at the counter or
    #: the door. Only on the owner's own GET /orders/{id}.
    handover_code: str | None = None
    handover_code_locked: bool = False
    #: Set on GET /orders/{id} when an ODOS rider is (or was) carrying it.
    delivery: ShopperPackageDeliveryRead | None = None

    model_config = ConfigDict(from_attributes=True)


class OrderRead(BaseModel):
    id: uuid.UUID
    order_number: str
    source: str
    status: str
    vendor_status: str
    payment_status: str
    payment_provider: str
    payment_reference: str | None
    subtotal_amount: float
    shipping_amount: float
    delivery_method: str
    total_amount: float
    progress: float | None
    tracking_eta: str | None
    cancellation_reason: str | None
    #: The dimensions that let a client tell "cancelled" apart from "cancelled
    #: and your money is back". Defaulted so an older build that has never seen
    #: them keeps parsing the payload unchanged.
    cancellation_status: str = "none"
    cancellation_requested_at: datetime | None = None
    cancellation_requested_role: str | None = None
    cancellation_reason_code: str | None = None
    cancellation_decided_at: datetime | None = None
    cancellation_decision_note: str | None = None
    refund_status: str = "not_applicable"
    refunds: list["OrderRefundRead"] = []
    delivery_instructions: str | None
    #: The day promised at checkout. Null on orders with flat delivery fees.
    deliver_on: date | None = None
    receiver_name: str | None = None
    #: A rider can be guided straight there, not just told the written address.
    has_map_pin: bool = False
    delivery_rating: int | None
    delivery_rated_at: datetime | None
    delivery_status: str
    dispatched_at: datetime | None
    confirmation_method: str | None
    delivery_problem_reason: str | None
    delivery_problem_reported_at: datetime | None
    auto_release_at: datetime | None
    settlement_status: str
    reschedule_requested_at: datetime | None
    reschedule_note: str | None
    dispatch_photo_url: str | None
    departure_notified_at: datetime | None
    address_full_name: str
    address_phone: str
    address_street: str
    address_city: str
    address_region: str
    #: Everything that finds the door but the town and region, in one line.
    address_line: str | None = None
    payment_type: str
    payment_label: str
    payment_network: str | None
    payment_phone: str | None
    payment_last4: str | None
    voucher_code: str | None
    voucher_title: str | None
    discount_amount: float
    placed_at: datetime
    paid_at: datetime | None
    delivered_at: datetime | None
    cancelled_at: datetime | None
    refunded_at: datetime | None
    created_at: datetime
    updated_at: datetime
    items: list[OrderItemRead]
    return_requests: list[ReturnRequestRead] = []
    timeline: list[OrderStatusEventRead] = []
    # One per shop on the order. Single-shop orders — most of them — carry
    # exactly one, and a client that ignores this field sees the order exactly
    # as it did before packages existed.
    packages: list[OrderPackageRead] = []

    model_config = ConfigDict(from_attributes=True)


class OrderRefundRead(BaseModel):
    """One attempt to return money, with the arithmetic that produced it.

    The breakdown is stored rather than recomputed, so a query months later is
    answered from what was true at the time rather than from prices that moved.
    """

    id: uuid.UUID
    reference: str
    amount: float
    currency: str
    status: str
    items_amount: float = 0
    delivery_amount: float = 0
    discount_withheld: float = 0
    gateway_fee_withheld: float = 0
    reason_code: str | None = None
    reason_note: str | None = None
    #: Present only once the money has actually moved.
    provider_reference: str | None = None
    failure_reason: str | None = None
    confirmed_at: datetime | None = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AdminOrderRefundRead(OrderRefundRead):
    """A refund as the finance desk needs to see it.

    KutanaPay has no refund endpoint, so paying one of these back is a person
    making a transfer by hand. That needs the order it belongs to and who to
    send it to — a reference and an amount alone are not actionable.

    Separate from `OrderRefundRead` so the customer contact details stay off
    the shopper-facing payload, where they have no business being.
    """

    order_id: uuid.UUID
    order_number: str
    customer_name: str | None = None
    customer_phone: str | None = None
    #: Set when the refund covers one shop's package rather than the whole order.
    vendor_user_id: uuid.UUID | None = None
    vendor_name: str | None = None
    order_total: float = 0
    #: Everything already refunded on this order, so an admin can see at a
    #: glance whether paying this one out would exceed what was collected.
    order_refunded_total: float = 0


class OrderCancellationRequest(BaseModel):
    """A shopper asking to cancel.

    The reason is a code rather than free text so cancellations can be counted
    and compared; the note is for anything the code cannot carry.
    """

    reason_code: str = Field(min_length=1, max_length=40)
    note: str | None = Field(default=None, max_length=500)


class OrderCancellationDecision(BaseModel):
    approve: bool
    note: str | None = Field(default=None, max_length=500)


class AdminRefundPaid(BaseModel):
    """Confirming a refund that was transferred outside ODOS."""

    provider_reference: str = Field(min_length=2, max_length=120)
    note: str | None = Field(default=None, max_length=500)


class VendorRefundRead(BaseModel):
    """A refund against a vendor's order, as the vendor needs to see it.

    Carries the order it belongs to and how long is left on the vendor's window,
    because a list of amounts with no context is not actionable.
    """

    id: uuid.UUID
    reference: str
    order_id: uuid.UUID
    order_number: str
    customer_name: str | None = None
    amount: float
    currency: str
    status: str
    reason_code: str | None = None
    reason_note: str | None = None
    #: True when this refund covers the whole order rather than just this vendor's part.
    whole_order: bool = False
    created_at: datetime
    #: Hours left before it escalates to ODOS. Negative once the window has passed.
    hours_remaining: float | None = None
    settled_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


class AdminRefundToWallet(BaseModel):
    """Paying a refund into the shopper's ODOS wallet.

    No provider_reference: ODOS performs this transfer, and the wallet transaction
    it creates is the reference. AdminRefundPaid still demands one, because that
    route records a transfer made outside ODOS.
    """

    note: str | None = Field(default=None, max_length=500)


class AdminRefundFailed(BaseModel):
    reason: str = Field(min_length=2, max_length=500)
