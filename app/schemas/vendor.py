import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models import VendorStatus
from app.models.inventory import MAX_STOCK
from app.schemas.money import OptionalPriceIn, OptionalPriceOut, PriceIn, PriceOut
from app.schemas.order import OrderStatusEventRead
from app.schemas.times import UtcDatetime


class VendorApplicationCategoryRead(BaseModel):
    """A category the application form can offer.

    `is_active` travels with the row so the form can say a dormant category will
    be reopened, rather than presenting it as though it were already live.
    """

    slug: str
    title: str
    subtitle: str
    is_active: bool

    model_config = ConfigDict(from_attributes=True)


class VendorApplicationRead(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    status: VendorStatus
    #: ["products"], ["services"] or both -- what this business applied to run.
    #: Defaulted so a client that has never seen the field keeps parsing the
    #: payload, and so applications predating it read as the product
    #: businesses they were.
    offerings: list[str] = Field(default_factory=lambda: ["products"])
    business_name: str
    business_category: str
    business_description: str
    phone_number: str
    whatsapp_number: str | None
    region: str
    city: str
    market_id: str | None
    store_location: str | None
    store_latitude: float | None = None
    store_longitude: float | None = None
    store_instagram_url: str | None = None
    store_facebook_url: str | None = None
    store_tiktok_url: str | None = None
    store_twitter_url: str | None = None
    store_whatsapp_url: str | None = None
    store_website_url: str | None = None
    store_name: str
    store_description: str | None
    ghana_card_number: str | None
    business_registration_number: str | None
    logo_image_url: str | None
    banner_image_url: str | None
    shop_image_url: str | None

    # --- The service half of the application --------------------------
    # Every one of these is null on a product-only application. Defaulted so
    # a client that predates them -- the shipped mobile app, the admin build
    # in production right now -- parses the payload unchanged.
    service_category_ids: list[str] = Field(default_factory=list)
    service_areas: list[str] = Field(default_factory=list)
    service_location_modes: list[str] = Field(default_factory=list)
    years_experience: int | None = None
    qualifications: list[str] = Field(default_factory=list)
    has_physical_premises: bool | None = None
    portfolio_image_urls: list[str] = Field(default_factory=list)

    #: Why the last review turned it down, in the admin's own words. Cleared when
    #: the application is resubmitted, so a pending one never carries a stale one.
    rejection_reason: str | None
    reviewed_at: datetime | None
    submitted_at: datetime
    created_at: datetime
    updated_at: datetime

    @field_validator(
        "service_category_ids",
        "service_areas",
        "service_location_modes",
        "qualifications",
        "portfolio_image_urls",
        mode="before",
    )
    @classmethod
    def _null_array_is_empty(cls, value: list[str] | None) -> list[str]:
        """A nullable array column reads as None, which is not a list.

        The default only applies when the attribute is absent; it is present
        and null here, so without this the response is `null` where the
        client was promised `[]`.
        """
        return value or []

    model_config = ConfigDict(from_attributes=True)
    #: Whether a business certificate is on file, not the certificate. The
    #: document carries a registered name and number and is only ever
    #: streamed to a reviewing admin through its own endpoint.
    has_business_certificate: bool = False


class VendorApplicationListItem(VendorApplicationRead):
    full_name: str
    email: str


class VendorApplicationReviewPayload(BaseModel):
    rejection_reason: str | None = Field(default=None, max_length=255)

    @field_validator("rejection_reason", mode="before")
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None


class VendorProfileRead(BaseModel):
    id: str
    user_id: uuid.UUID
    status: VendorStatus
    business_name: str
    business_category: str
    business_description: str
    phone_number: str
    whatsapp_number: str | None
    created_at: datetime
    store_id: str | None
    store_name: str | None
    rejection_reason: str | None


class VendorDashboardRead(BaseModel):
    store_name: str
    vendor_status: VendorStatus
    total_products: int
    active_products: int
    pending_orders: int
    processing_orders: int = 0
    completed_orders: int
    cancelled_orders: int = 0
    total_sales: float
    today_sales: float = 0
    today_orders: int = 0
    low_stock_count: int = 0
    out_of_stock_count: int = 0
    avg_rating: float | None = None
    review_count: int = 0
    customer_count: int = 0
    currency: str = "GHS"
    available_balance: float = 0
    pending_withdrawal_balance: float = 0
    lifetime_earnings: float = 0
    total_commission: float = 0
    active_voucher_count: int = 0
    is_on_vacation: bool = False


class VendorReviewRead(BaseModel):
    id: uuid.UUID
    product_id: str
    product_title: str
    product_image_url: str | None = None
    rating: float
    comment: str
    customer_name: str | None = None
    is_hidden: bool = False
    vendor_reply: str | None = None
    vendor_replied_at: datetime | None = None
    created_at: datetime


class VendorReviewReplyUpdate(BaseModel):
    reply: str = Field(min_length=1, max_length=1000)

    @field_validator("reply", mode="before")
    @classmethod
    def strip_reply(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value


class VendorCustomerRead(BaseModel):
    customer_key: str
    customer_name: str
    customer_phone: str | None = None
    order_count: int
    total_spent: float
    last_order_at: datetime | None = None
    currency: str = "GHS"


class VendorStoreRead(BaseModel):
    id: str
    vendor_id: str
    name: str
    slug: str
    description: str
    category: str
    audience_slugs: list[str] | None = None
    market_id: str | None
    market_slug: str | None
    location: str | None
    phone: str | None = None
    #: The stored store email, shown so the vendor can see, edit or clear it (D19).
    email: str | None = None
    #: Whether phone/email show on the public storefront (D10).
    contact_public: bool = False
    #: When the vendor last saved the contact details. Until then they stay
    #: private even with contact_public on (D19).
    contact_confirmed_at: datetime | None = None
    latitude: float | None = None
    longitude: float | None = None
    instagram_url: str | None = None
    facebook_url: str | None = None
    tiktok_url: str | None = None
    twitter_url: str | None = None
    whatsapp_url: str | None = None
    website_url: str | None = None
    region: str
    city: str
    banner_image_url: str | None
    logo_image_url: str | None
    status: str
    #: What this shop trades in: ["products"], ["services"] or both. The
    #: dashboard needs it to stop showing a plumber an inventory section and a
    #: shop a bookings calendar. Defaulted so an older client that has never
    #: seen the field keeps parsing the payload.
    offerings: list[str] = Field(default_factory=lambda: ["products"])
    #: The store-level provider review, separate from `status`: a shop can be
    #: trading while its service side is still being checked.
    provider_verification: str = "unverified"
    is_on_vacation: bool = False
    vacation_message: str | None = None
    business_hours: dict | None = None
    #: Whether ODOS has checked this is a registered business.
    #: unverified | pending | verified.
    verification_status: str = "unverified"
    verified_at: datetime | None = None
    #: Whether a certificate is on file, not the certificate itself. The
    #: document carries a registered name and number and is only ever
    #: streamed to a verification admin through its own endpoint.
    has_business_certificate: bool = False


class VendorDeliverySettingsRead(BaseModel):
    """What this shop charges to deliver, and what ODOS would charge if it
    didn't set its own.

    Both halves are returned together on purpose: the settings screen shows
    the platform figure as the placeholder in each empty field, so a vendor
    can see exactly what they are overriding rather than guessing.
    """

    #: None means "not set — the platform default applies".
    economy_fee: float | None = None
    express_fee: float | None = None
    same_day_fee: float | None = None
    free_delivery_threshold: float | None = None
    express_enabled: bool = True
    same_day_enabled: bool = True

    # Platform fallbacks, for placeholder text.
    default_economy_fee: float
    default_express_fee: float
    default_same_day_fee: float
    default_free_delivery_threshold: float
    #: While on, an empty day, fast or free-delivery field follows the distance,
    #: and the flat defaults above only reach older versions of the app.
    distance_pricing: bool = False

    #: What the customer sees on this shop's card right now.
    badge: str | None = None
    #: Ceilings enforced server-side, surfaced so the form can validate early.
    max_fee: float
    max_free_delivery_threshold: float
    #: True once the shop has set any of its own numbers.
    is_custom: bool = False

    # --- Who delivers (stage 1) ---------------------------------------------
    #: own | odos | hybrid
    delivery_mode: str = "own"
    hybrid_fallback_minutes: int = 10
    #: Whether ODOS riders can serve this shop at all (courier product on, and
    #: a zone covers the shop's pin or a default zone exists). When False the
    #: odos/hybrid options are refused with 422.
    odos_delivery_available: bool = False
    #: The shop's own riders on the ODOS app who may currently work.
    active_rider_count: int = 0


class VendorDeliverySettingsUpdate(BaseModel):
    """Null clears an override and returns that field to the platform default.

    Zero is a real price, not a clear: a shop setting `economy_fee` to 0 is
    saying "I deliver free", and setting `free_delivery_threshold` to 0 is
    saying the same thing more strongly. Only None falls back.
    """

    economy_fee: float | None = Field(default=None, ge=0)
    express_fee: float | None = Field(default=None, ge=0)
    same_day_fee: float | None = Field(default=None, ge=0)
    free_delivery_threshold: float | None = Field(default=None, ge=0)
    express_enabled: bool | None = None
    same_day_enabled: bool | None = None
    delivery_mode: Literal["own", "odos", "hybrid"] | None = None
    hybrid_fallback_minutes: int | None = Field(default=None, ge=2, le=120)


class VendorRider(BaseModel):
    courier_id: uuid.UUID
    full_name: str | None
    phone_number: str | None
    vehicle_type: str
    plate_number: str | None
    #: active | suspended
    status: str
    is_online: bool
    total_deliveries: int
    rating: float | None
    last_active_at: datetime | None


class RiderOption(BaseModel):
    courier_id: uuid.UUID
    name: str
    vehicle_type: str
    #: To reach the shop. Null when the rider's position isn't known.
    minutes_away: int | None
    rating: float | None
    total_deliveries: int
    #: online | busy | offline
    state: str


class RiderOptionsRead(BaseModel):
    #: The order is packed and no rider has it.
    can_choose: bool
    own: list[RiderOption]
    odos: list[RiderOption]


class ChooseRiderRequest(BaseModel):
    courier_id: uuid.UUID


class ChangeRiderRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=160)


class RiderChoiceRead(BaseModel):
    delivery_id: uuid.UUID
    status: str
    #: assigned: the shop's own rider has it. asked: ODOS riders are being asked.
    result: str


class VendorRiderInviteRead(BaseModel):
    id: uuid.UUID
    full_name: str
    phone_number: str
    #: pending | accepted | revoked
    status: str
    created_at: datetime


class VendorRidersRead(BaseModel):
    riders: list[VendorRider]
    invites: list[VendorRiderInviteRead]


class VendorRiderInviteCreate(BaseModel):
    full_name: str = Field(min_length=2, max_length=160)
    phone_number: str = Field(min_length=9, max_length=30)


class VendorVoucherRead(BaseModel):
    id: uuid.UUID
    code: str
    title: str
    description: str | None = None
    issuer_name: str | None = None
    owner_type: str = "vendor"
    availability: str
    reward_text: str
    discount_type: str
    discount_value: float
    min_subtotal: float
    max_discount: float | None = None
    usage_limit: int | None = None
    per_user_limit: int | None = None
    is_active: bool
    status: str
    redemption_count: int
    unique_user_count: int
    total_discount_amount: float
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    approval_status: str = "approved"
    campaign_tag: str | None = None
    review_notes: str | None = None
    product_ids: list[str] | None = None
    excluded_product_ids: list[str] | None = None
    created_at: datetime


class VendorVoucherUpsert(BaseModel):
    code: str = Field(min_length=2, max_length=40)
    title: str = Field(min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=255)
    issuer_name: str | None = Field(default=None, max_length=120)
    availability: str = Field(default="claim", min_length=1, max_length=20)
    discount_type: str = Field(min_length=1, max_length=20)
    discount_value: float = Field(ge=0)
    min_subtotal: float = Field(default=0, ge=0)
    max_discount: float | None = Field(default=None, ge=0)
    usage_limit: int | None = Field(default=None, ge=1)
    per_user_limit: int | None = Field(default=None, ge=1)
    is_active: bool = True
    starts_at: UtcDatetime | None = None
    ends_at: UtcDatetime | None = None
    product_ids: list[str] | None = None
    excluded_product_ids: list[str] | None = None

    @field_validator("code", mode="before")
    @classmethod
    def normalize_code(cls, value: str) -> str:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("title", "description", "issuer_name", mode="before")
    @classmethod
    def strip_voucher_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None

    @field_validator("availability", "discount_type", mode="before")
    @classmethod
    def normalize_voucher_modes(cls, value: str) -> str:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("product_ids", "excluded_product_ids", mode="before")
    @classmethod
    def normalize_product_lists(cls, value: list[str] | None) -> list[str] | None:
        if not isinstance(value, list):
            return value
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        return cleaned or None


class VendorVoucherRedemptionRead(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    voucher_code: str
    discount_amount: float
    user_id: uuid.UUID
    created_at: datetime


class VendorFlashSaleNominationCreate(BaseModel):
    product_id: str = Field(min_length=1, max_length=100)
    event_id: uuid.UUID | None = None
    proposed_price: OptionalPriceIn = None
    proposed_old_price: OptionalPriceIn = None
    stock_limit: int | None = Field(default=None, ge=1)
    max_per_user: int | None = Field(default=None, ge=1)
    vendor_note: str | None = Field(default=None, max_length=255)


class VendorFlashSaleNominationRead(BaseModel):
    id: uuid.UUID
    event_id: uuid.UUID | None = None
    event_title: str | None = None
    #: The sale is over, so an entry still waiting will not be reviewed.
    event_ended: bool = False
    product_id: str
    product_title: str | None = None
    product_image_url: str | None = None
    proposed_price: OptionalPriceOut = None
    proposed_old_price: OptionalPriceOut = None
    stock_limit: int | None = None
    units_sold: int | None = None
    units_remaining: int | None = None
    max_per_user: int | None = None
    vendor_note: str | None = None
    status: str
    review_notes: str | None = None
    created_at: datetime
    updated_at: datetime


class VendorVoucherGiftPayload(BaseModel):
    recipient_email: str = Field(min_length=3, max_length=255)
    note: str | None = Field(default=None, max_length=255)

    @field_validator("recipient_email", mode="before")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("note", mode="before")
    @classmethod
    def strip_note(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None


class VendorWalletTransactionRead(BaseModel):
    id: uuid.UUID
    kind: str
    title: str
    amount: float
    gross_amount: float | None = None
    commission_amount: float | None = None
    balance_after: float
    order_id: uuid.UUID | None = None
    return_request_id: uuid.UUID | None = None
    withdrawal_request_id: uuid.UUID | None = None
    created_at: datetime


class VendorWithdrawalRequestRead(BaseModel):
    id: uuid.UUID
    status: str
    amount: float
    note: str | None = None
    admin_note: str | None = None
    payout_method_type: str
    payout_account_name: str
    payout_account_number_masked: str
    payout_provider: str | None = None
    transfer_failure_reason: str | None = None
    reviewed_by_user_id: uuid.UUID | None = None
    reviewed_by_name: str | None = None
    reviewed_at: datetime | None = None
    paid_at: datetime | None = None
    transfer_initiated_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class VendorWalletReleaseRead(BaseModel):
    order_id: uuid.UUID
    order_number: str
    amount: float
    release_at: datetime


class VendorWalletRead(BaseModel):
    id: uuid.UUID
    vendor_user_id: uuid.UUID
    currency: str
    available_balance: float
    #: Part of available_balance still inside the return window or under an
    #: open return; not withdrawable yet (BIZ-007).
    held_balance: float = 0.0
    #: What a withdrawal may take now: available_balance - held_balance.
    withdrawable_balance: float = 0.0
    earnings_hold_days: int = 0
    pending_withdrawal_balance: float
    lifetime_earnings: float
    total_withdrawn: float
    total_commission: float
    commission_rate: float
    payout_method_type: str | None = None
    payout_account_name: str | None = None
    payout_account_number_masked: str | None = None
    payout_provider: str | None = None
    recent_transactions: list[VendorWalletTransactionRead]
    withdrawal_requests: list[VendorWithdrawalRequestRead]
    #: Held orders and the day each is due.
    upcoming_releases: list[VendorWalletReleaseRead] = []


class VendorPayoutInstitutionRead(BaseModel):
    code: str
    name: str
    payout_method_type: str
    currency: str


class VendorWalletPayoutDetailsUpdate(BaseModel):
    payout_method_type: str = Field(min_length=2, max_length=30)
    payout_account_name: str = Field(min_length=2, max_length=120)
    payout_account_number: str = Field(min_length=4, max_length=80)
    payout_provider: str = Field(min_length=2, max_length=120)

    @field_validator(
        "payout_method_type",
        "payout_account_name",
        "payout_account_number",
        "payout_provider",
        mode="before",
    )
    @classmethod
    def strip_payout_fields(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None

    @field_validator("payout_method_type", mode="after")
    @classmethod
    def normalize_payout_method(cls, value: str) -> str:
        return value.lower().replace(" ", "_")


class VendorWithdrawalCreate(BaseModel):
    amount: float = Field(gt=0)
    note: str | None = Field(default=None, max_length=255)

    @field_validator("note", mode="before")
    @classmethod
    def strip_withdrawal_note(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None


class VendorProductCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=1000)
    category: str = Field(min_length=1, max_length=120)
    category_slug: str | None = Field(default=None, max_length=120)
    subcategory: str | None = Field(default=None, max_length=120)
    price: PriceIn
    old_price: OptionalPriceIn = None
    stock: int = Field(ge=0)
    image_key: str = Field(default="bag", min_length=1, max_length=100)
    image_url: str | None = Field(default=None, max_length=500)
    image_urls: list[str] | None = None
    placement_tags: list[str] | None = None
    color_options: list[str] | None = None
    size_options: list[str] | None = None
    specifications: list[str] | None = None
    is_returnable: bool = True
    package_size: Literal["small", "medium", "large"] = "small"
    #: Price negotiation. The floor is returned only here, on the vendor's own
    #: authenticated view of their product — never in any public schema.
    is_negotiable: bool = False
    min_acceptable_price: OptionalPriceIn = None
    negotiation_max_quantity: int | None = Field(default=None, ge=1, le=99)
    negotiation_note: str | None = Field(default=None, max_length=255)

    @field_validator(
        "name",
        "description",
        "category",
        "category_slug",
        "subcategory",
        "image_key",
        "image_url",
        mode="before",
    )
    @classmethod
    def strip_product_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None

    @field_validator(
        "image_urls",
        "placement_tags",
        "color_options",
        "size_options",
        "specifications",
        mode="before",
    )
    @classmethod
    def normalize_lists(cls, value):
        if value is None:
            return None
        if isinstance(value, str):
            parts = [item.strip() for item in value.split(",")]
            return [item for item in parts if item]
        if isinstance(value, list):
            cleaned = [str(item).strip() for item in value if str(item).strip()]
            return cleaned or None
        return value


class VendorProductUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, min_length=1, max_length=1000)
    category: str | None = Field(default=None, min_length=1, max_length=120)
    category_slug: str | None = Field(default=None, max_length=120)
    subcategory: str | None = Field(default=None, max_length=120)
    price: OptionalPriceIn = None
    old_price: OptionalPriceIn = None
    stock: int | None = Field(default=None, ge=0)
    image_key: str | None = Field(default=None, min_length=1, max_length=100)
    image_url: str | None = Field(default=None, max_length=500)
    image_urls: list[str] | None = None
    placement_tags: list[str] | None = None
    color_options: list[str] | None = None
    size_options: list[str] | None = None
    specifications: list[str] | None = None
    is_returnable: bool | None = None
    package_size: Literal["small", "medium", "large"] | None = None
    #: Price negotiation. The floor is returned only here, on the vendor's own
    #: authenticated view of their product — never in any public schema.
    #:
    #: Nullable, unlike on create, because this is a PATCH: the route passes
    #: every Form field explicitly, so one the vendor never touched still
    #: arrives as None. As a plain `bool = False` that was two bugs at once.
    #: A None raised ValidationError inside the handler, so every edit that
    #: omitted the field became a 500 -- which is why products could not be
    #: edited from the app at all, since it never sends this field. And had
    #: the None been accepted, it would have silently switched negotiation off
    #: and wiped the vendor's private floor on every unrelated edit. None now
    #: means "leave alone", matching every other field here; the column is
    #: NOT NULL, so the controller's non-nullable sweep drops it.
    is_negotiable: bool | None = None
    min_acceptable_price: OptionalPriceIn = None
    negotiation_max_quantity: int | None = Field(default=None, ge=1, le=99)
    negotiation_note: str | None = Field(default=None, max_length=255)
    status: str | None = Field(default=None, min_length=1, max_length=30)

    @field_validator(
        "name",
        "description",
        "category",
        "category_slug",
        "subcategory",
        "image_key",
        "image_url",
        "status",
        mode="before",
    )
    @classmethod
    def strip_product_update_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None

    @field_validator(
        "image_urls",
        "placement_tags",
        "color_options",
        "size_options",
        "specifications",
        mode="before",
    )
    @classmethod
    def normalize_update_lists(cls, value):
        if value is None:
            return None
        if isinstance(value, str):
            parts = [item.strip() for item in value.split(",")]
            return [item for item in parts if item]
        if isinstance(value, list):
            cleaned = [str(item).strip() for item in value if str(item).strip()]
            return cleaned or None
        return value


class VendorOrderStatusUpdate(BaseModel):
    status: str = Field(min_length=1, max_length=30)
    #: "It will be packed in 30 minutes": a rider is sent for that time.
    ready_in_minutes: int | None = Field(default=None, ge=5, le=2880)


class VendorHandoverCode(BaseModel):
    code: str = Field(pattern=r"^\s*\d{4}\s*$")


class VendorProductStatusUpdate(BaseModel):
    status: str = Field(min_length=1, max_length=30)

    @field_validator("status", mode="before")
    @classmethod
    def normalize_status(cls, value: str) -> str:
        return value.strip().lower() if isinstance(value, str) else value


class VendorProductStockUpdate(BaseModel):
    stock: int = Field(ge=0, le=MAX_STOCK)
    #: The count the seller was looking at. Left out, the new count is taken as it is.
    stock_was: int | None = Field(default=None, ge=0)


class VendorProductBulkUpdate(BaseModel):
    product_ids: list[str] = Field(min_length=1, max_length=50)
    stock: int | None = Field(default=None, ge=0, le=MAX_STOCK)
    status: str | None = Field(default=None, max_length=30)

    @model_validator(mode="after")
    def require_stock_or_status(self) -> "VendorProductBulkUpdate":
        if self.stock is None and not (self.status or "").strip():
            raise ValueError("Provide stock and/or status for bulk update.")
        return self


class VendorInventoryMovementRead(BaseModel):
    id: uuid.UUID
    product_id: str
    delta: int
    stock_after: int
    reason: str
    reference_type: str | None = None
    reference_id: str | None = None
    note: str | None = None
    created_at: datetime
    created_by_user_id: uuid.UUID | None = None


class VendorInventoryFeedRead(BaseModel):
    """One stock movement, with enough product context to read on its own.

    `VendorInventoryMovementRead` is scoped to a product the caller already
    chose, so it can omit the title. A cross-catalog feed cannot — a list of
    deltas with no product names is unreadable.
    """

    id: uuid.UUID
    product_id: str
    product_title: str
    delta: int
    stock_after: int
    reason: str
    note: str | None = None
    created_at: datetime


class VendorProductRead(BaseModel):
    id: str
    store_id: str
    vendor_id: str
    name: str
    description: str
    category: str
    category_slug: str | None = None
    subcategory: str | None = None
    price: PriceOut
    old_price: OptionalPriceOut = None
    discount: str | None = None
    stock: int
    reserved_stock: int = 0
    available_stock: int = 0
    image_key: str
    image_url: str | None
    image_urls: list[str] | None = None
    placement_tags: list[str] | None = None
    color_options: list[str] | None = None
    size_options: list[str] | None = None
    specifications: list[str] | None = None
    is_returnable: bool
    package_size: str = "small"
    #: Price negotiation. The floor appears here because this schema is only
    #: ever returned to the vendor who owns the product.
    is_negotiable: bool = False
    min_acceptable_price: OptionalPriceOut = None
    negotiation_max_quantity: int | None = None
    negotiation_note: str | None = None
    status: str
    created_at: datetime
    updated_at: datetime


class VendorOrderItemRead(BaseModel):
    id: uuid.UUID
    product_id: str
    title: str
    quantity: int
    unit_price: float
    image_url: str | None = None
    selected_color: str | None = None
    selected_size: str | None = None


class VendorOrderDeliveryRead(BaseModel):
    """Who is carrying this shop's package, when ODOS delivery is involved.

    The rider is named as "First L." and their phone is shared only while they
    hold the delivery (accepted, not yet finished) -- enough for the shop to
    hand over the parcel, without keeping a rider's number on file forever.
    """

    id: uuid.UUID
    status: str
    #: odos | vendor
    fleet: str
    rider_name: str | None = None
    rider_phone: str | None = None
    vehicle_type: str | None = None
    accepted_at: datetime | None = None
    picked_up_at: datetime | None = None
    delivered_at: datetime | None = None
    #: The code the shop gives the rider at handover. Only while a rider is
    #: collecting (accepted .. pickup_verification); never sent to the rider.
    pickup_code: str | None = None
    #: Wrong pickup-code tries the rider has left (5 locks the code); null
    #: outside the pickup window.
    code_attempts_left: int | None = None
    #: The search for a rider ended without one: the shop may ask again.
    can_ask_again: bool = False
    #: Plain-words step for the seller order page.
    step_label: str | None = None


class VendorOrderRead(BaseModel):
    id: uuid.UUID
    order_number: str
    # --- This vendor's package on the order ---
    # Every status field below describes *this shop's* bag, not the order as a
    # whole. On a shared cart the order-level roll-up reports the slowest shop,
    # which would tell a vendor who dispatched an hour ago that their items are
    # still being packed.
    package_id: uuid.UUID | None = None
    package_number: int = 1
    #: How many shops are on this order, so the app can say "1 of 3" and the
    #: vendor understands why the customer may be asking about someone else's
    #: items.
    package_count: int = 1
    #: What this vendor is paid for delivering their own package — on top of
    #: the goods, and never commissioned.
    delivery_fee: float = 0.0
    #: What this shop pays towards the trip if an ODOS rider carries it.
    shop_delivery_share: float = 0.0
    customer_name: str | None
    customer_phone: str | None = None
    delivery_method: str | None = None
    address_street: str | None = None
    address_city: str | None = None
    address_region: str | None = None
    address_line: str | None = None
    payment_label: str | None = None
    product_count: int
    total_amount: float
    gross_amount: float | None = None
    commission_amount: float | None = None
    net_amount: float | None = None
    is_settled: bool = False
    currency: str = "GHS"
    status: str
    delivery_status: str = "not_dispatched"
    delivery_problem_reason: str | None = None
    delivery_instructions: str | None = None
    reschedule_requested_at: datetime | None = None
    reschedule_note: str | None = None
    dispatch_photo_url: str | None = None
    departure_notified_at: datetime | None = None
    placed_at: datetime | None = None
    paid_at: datetime | None = None
    created_at: datetime
    #: A cancellation the shopper has asked for and this vendor must answer.
    #: Defaulted so an older mobile build that has never seen these keeps
    #: parsing the payload unchanged. "requested" is the only value that needs
    #: the vendor to do anything.
    cancellation_status: str = "none"
    cancellation_requested_at: datetime | None = None
    cancellation_requested_role: str | None = None
    cancellation_reason_code: str | None = None
    #: The shopper's own words, where they gave any.
    cancellation_reason: str | None = None
    refund_status: str = "not_applicable"
    #: The ODOS delivery for this shop's package, if one exists.
    delivery: VendorOrderDeliveryRead | None = None
    #: The day it was promised for; null for orders with flat delivery fees.
    deliver_on: date | None = None
    ready_by: datetime | None = None
    ready_at: datetime | None = None
    #: One ODOS rider collects this order from every shop on it, so this shop
    #: packs its part and sends nothing itself.
    odos_collects: bool = False
    #: The shop types the shopper's code to finish the order: at the counter for
    #: `delivery_method` "collect", at the door for the shop's own person.
    needs_customer_code: bool = False
    #: Whom the shopper named to take it in, when it isn't them.
    receiver_name: str | None = None
    items: list[VendorOrderItemRead]
    timeline: list[OrderStatusEventRead] = []


class VendorReturnRequestRead(BaseModel):
    id: uuid.UUID
    order_id: uuid.UUID
    order_number: str
    order_item_id: uuid.UUID
    product_id: str
    product_title: str
    product_image_url: str | None = None
    customer_name: str | None = None
    request_type: str
    status: str
    quantity: int
    reason: str
    details: str | None = None
    evidence_image_urls: list[str] | None = None
    admin_note: str | None = None
    refund_amount: float | None = None
    #: The refund is above what a shop may pay back itself.
    odos_settles: bool = False
    created_at: datetime
    updated_at: datetime


class VendorReturnRequestUpdate(BaseModel):
    status: str = Field(min_length=1, max_length=30)
    vendor_note: str | None = Field(default=None, max_length=1000)

    @field_validator("status", "vendor_note", mode="before")
    @classmethod
    def normalize_fields(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value
        cleaned = value.strip()
        return cleaned or None


class VendorTopProductRead(BaseModel):
    product_id: str
    product_title: str
    product_image_url: str | None = None
    units_sold: int
    gross_sales: float


class VendorProductPerformanceRead(BaseModel):
    """Sales performance for one SKU over a window.

    Unlike `VendorTopProductRead`, which is capped at the five best sellers for
    the dashboard, this is returned for every product the vendor has sold in
    the window — the Products and Stock screens annotate each row with it, and
    a product missing from the response simply sold nothing.
    """

    product_id: str
    units_sold: int
    gross_sales: float
    order_count: int
    last_sold_at: datetime | None = None


class VendorAnalyticsDailyPoint(BaseModel):
    date: str
    sales: float
    orders: int


class VendorAnalyticsRead(BaseModel):
    currency: str = "GHS"
    period: str = "30d"
    today_sales: float
    week_sales: float
    today_orders: int
    week_orders: int
    period_sales: float = 0
    period_orders: int = 0
    open_returns: int
    top_products: list[VendorTopProductRead]
    daily_points: list[VendorAnalyticsDailyPoint] = []


class VendorStoreSectionRead(BaseModel):
    id: uuid.UUID
    title: str
    slug: str
    description: str | None = None
    cover_image_url: str | None = None
    sort_order: int
    is_active: bool
    product_count: int = 0

    model_config = ConfigDict(from_attributes=True)


class VendorStoreSectionCreate(BaseModel):
    title: str = Field(min_length=1, max_length=80)
    description: str | None = Field(default=None, max_length=500)

    @field_validator("title", mode="before")
    @classmethod
    def strip_title(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value


class VendorStoreSectionUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=80)
    #: Sent as "" to clear. Absent means "leave it alone", which is why this is
    #: not simply `str | None` with None meaning both.
    description: str | None = Field(default=None, max_length=500)
    is_active: bool | None = None

    @field_validator("title", mode="before")
    @classmethod
    def strip_title(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) else value


class VendorStoreSectionReorder(BaseModel):
    section_ids: list[uuid.UUID] = Field(min_length=1)


class VendorStoreSectionProductsUpdate(BaseModel):
    product_ids: list[str] = Field(min_length=1)


class VendorStoreSectionProductsReplace(BaseModel):
    """The complete shelf after editing.

    Replace rather than add, because a multi-select picker has to be able to
    express a removal: with add-only semantics, unticking a product in the
    editor would silently leave it on the shelf.
    """

    product_ids: list[str] = Field(default_factory=list)


class VendorStoreSectionSuggestions(BaseModel):
    titles: list[str]
