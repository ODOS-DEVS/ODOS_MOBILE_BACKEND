import re
import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.core.password_policy import PasswordRejected, validate_password
from app.core.person_name import clean_person_name, holds_a_link
from app.core.phone import is_valid_ghana_phone, normalize_ghana_phone
from app.core.place_name import clean_place_name
from app.models import UserRole, VendorStatus


EARLIEST_BIRTH_YEAR = 1900


def _checked_name(value: str | None) -> str | None:
    if value is None:
        return None
    name = clean_person_name(value)
    if len(name) < 2:
        raise ValueError("Enter your full name.")
    if holds_a_link(name):
        raise ValueError("A name can't contain a web address.")
    return name


class UserCreate(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    email: EmailStr
    # The real rule lives in `password_policy`; the field bound stays low so a
    # short password is refused with that module's wording rather than a
    # generic "string too short".
    password: str = Field(min_length=1, max_length=72)
    phone_number: str | None = Field(default=None, max_length=30)

    @field_validator("full_name", "phone_number", mode="before")
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value

        cleaned_value = value.strip()
        return cleaned_value or None

    @field_validator("full_name")
    @classmethod
    def check_name(cls, value: str) -> str | None:
        return _checked_name(value)

    @field_validator("phone_number")
    @classmethod
    def check_phone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_valid_ghana_phone(value):
            raise ValueError("Phone number must be 10 digits (e.g. 0541234567).")
        return normalize_ghana_phone(value)

    @field_validator("password")
    @classmethod
    def enforce_password_policy(cls, value: str) -> str:
        try:
            return validate_password(value)
        except PasswordRejected as exc:
            raise ValueError(str(exc)) from exc


class UserLogin(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=72)

    @field_validator("password")
    @classmethod
    def validate_bcrypt_password_length(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must be 72 bytes or fewer.")

        return value


class GoogleAuthRequest(BaseModel):
    id_token: str = Field(min_length=1)
    picture_url: str | None = Field(default=None, max_length=2000)


class AppleAuthRequest(BaseModel):
    identity_token: str = Field(min_length=1)
    #: Apple returns the name ONLY on the very first authorization, and never
    #: again — not even after the app is deleted and reinstalled. The client
    #: forwards it when present; afterwards we rely on what was stored then.
    full_name: str | None = Field(default=None, max_length=120)


class VerifyEmailRequest(BaseModel):
    code: str = Field(pattern=r"^\d{6}$")


class ConfirmEmailVerificationRequest(BaseModel):
    """Verifying without a session.

    An account that has not verified cannot log in, so it has no bearer token
    to present -- the authenticated `/auth/verify-email` is unreachable
    exactly when it is needed. Same shape as the password-reset code step,
    which has always worked this way for the same reason.
    """

    email: EmailStr
    code: str = Field(pattern=r"^\d{6}$")


class ResendEmailVerificationRequest(BaseModel):
    email: EmailStr


class SendPhoneVerificationRequest(BaseModel):
    phone_number: str = Field(min_length=7, max_length=30)
    link_to_profile: bool = True

    @field_validator("phone_number", mode="before")
    @classmethod
    def strip_phone(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value


class VerifyPhoneRequest(BaseModel):
    phone_number: str = Field(min_length=7, max_length=30)
    code: str = Field(pattern=r"^\d{6}$")
    link_to_profile: bool = True

    @field_validator("phone_number", mode="before")
    @classmethod
    def strip_phone(cls, value: str) -> str:
        return value.strip() if isinstance(value, str) else value


class VerifiedPhonesResponse(BaseModel):
    phones: list[str]


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class VerifyPasswordResetCodeRequest(BaseModel):
    email: EmailStr
    code: str = Field(pattern=r"^\d{6}$")


class PasswordResetTokenResponse(BaseModel):
    message: str
    reset_token: str


class ResetPasswordRequest(BaseModel):
    email: EmailStr
    reset_token: str = Field(min_length=1)
    new_password: str = Field(min_length=1, max_length=72)

    @field_validator("new_password")
    @classmethod
    def enforce_password_policy(cls, value: str) -> str:
        # Same rule as signup. A reset that accepts a password signup would
        # refuse is a way round the policy, not a convenience.
        try:
            return validate_password(value)
        except PasswordRejected as exc:
            raise ValueError(str(exc)) from exc


class WishlistItemCreate(BaseModel):
    product_id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=255)
    image_url: str | None = Field(default=None, max_length=500)
    category: str | None = Field(default=None, max_length=120)
    price: str | None = Field(default=None, max_length=50)
    old_price: str | None = Field(default=None, max_length=50)
    rating: str | None = Field(default=None, max_length=50)
    reviews: str | None = Field(default=None, max_length=50)

    @field_validator(
        "product_id",
        "title",
        "image_url",
        "category",
        "price",
        "old_price",
        "rating",
        "reviews",
        mode="before",
    )
    @classmethod
    def strip_wishlist_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value

        cleaned_value = value.strip()
        return cleaned_value or None


class WishlistItemRead(BaseModel):
    id: uuid.UUID
    product_id: str
    title: str
    image_url: str | None
    category: str | None
    price: str | None
    old_price: str | None
    rating: str | None
    reviews: str | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class CartItemCreate(BaseModel):
    product_id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=255)
    image_url: str | None = Field(default=None, max_length=500)
    image_key: str | None = Field(default=None, max_length=100)
    category: str | None = Field(default=None, max_length=120)
    price: str = Field(min_length=1, max_length=50)
    quantity: int = Field(default=1, ge=1, le=99)

    @field_validator(
        "product_id",
        "title",
        "image_url",
        "image_key",
        "category",
        "price",
        mode="before",
    )
    @classmethod
    def strip_cart_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value

        cleaned_value = value.strip()
        return cleaned_value or None


class CartItemUpdate(BaseModel):
    quantity: int = Field(ge=1, le=99)


class CartItemRead(BaseModel):
    id: uuid.UUID
    product_id: str
    title: str
    image_url: str | None
    image_key: str | None
    category: str | None
    price: str
    quantity: int
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class UserUpdate(BaseModel):
    full_name: str | None = Field(default=None, min_length=2, max_length=120)
    phone_number: str | None = Field(default=None, max_length=30)
    avatar_url: str | None = Field(default=None, max_length=500)
    date_of_birth: date | None = None
    gender: str | None = Field(default=None, max_length=30)
    city: str | None = Field(default=None, max_length=120)
    region: str | None = Field(default=None, max_length=120)
    allow_notifications: bool | None = None
    discount_notifications: bool | None = None
    store_notifications: bool | None = None
    vendor_order_notifications: bool | None = None
    vendor_notify_orders: bool | None = None
    vendor_notify_inventory: bool | None = None
    vendor_notify_reviews: bool | None = None
    vendor_notify_payouts: bool | None = None
    system_notifications: bool | None = None
    location_notifications: bool | None = None
    location_updates: bool | None = None
    personalization_enabled: bool | None = None
    analytics_enabled: bool | None = None

    @field_validator(
        "full_name",
        "phone_number",
        "avatar_url",
        "gender",
        "city",
        "region",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        if not isinstance(value, str):
            return value

        cleaned_value = value.strip()
        return cleaned_value or None

    @field_validator("full_name")
    @classmethod
    def check_name(cls, value: str | None) -> str | None:
        return _checked_name(value)

    @field_validator("date_of_birth")
    @classmethod
    def check_birth_date(cls, value: date | None) -> date | None:
        if value and not (EARLIEST_BIRTH_YEAR <= value.year and value <= date.today()):
            raise ValueError("Enter your real date of birth.")
        return value

    @field_validator("gender")
    @classmethod
    def validate_gender(cls, value: str | None) -> str | None:
        """Male, Female, or not said.

        The column is a free String(30) and accepted anything, so the form and
        the database could disagree about what a valid answer was. Null stays
        valid -- declining is a real answer and the only way to clear it.

        Case is normalised rather than rejected: a client sending "male" means
        the same thing, and failing a save over capitalisation helps nobody.
        Existing rows are untouched; this constrains only what is written from
        here on.
        """
        if value is None:
            return None
        normalized = value.strip().title()
        if normalized not in {"Male", "Female"}:
            raise ValueError("Gender must be Male or Female.")
        return normalized

    @field_validator("city", "region")
    @classmethod
    def validate_place_name(cls, value: str | None) -> str | None:
        """A town or region typed by hand.

        Custom entries are allowed on purpose -- the official lists will never
        hold every community in Ghana, and refusing an unlisted one teaches
        people to pick a wrong neighbour instead. But "allowed" is not
        "anything": collapse whitespace, require something pronounceable, and
        cap the length.
        """
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if not cleaned:
            return None
        if len(cleaned) > 120:
            raise ValueError("That place name is too long.")
        # At least two letters somewhere, so "..." and "12345" do not become
        # someone's recorded home town.
        if len(re.findall(r"[^\W\d_]", cleaned, flags=re.UNICODE)) < 2:
            raise ValueError("Enter a real town or region name.")
        return cleaned

    @field_validator("city")
    @classmethod
    def check_city(cls, value: str | None) -> str | None:
        return None if value is None else clean_place_name(value)


class UserRead(BaseModel):
    id: uuid.UUID
    full_name: str
    email: EmailStr
    phone_number: str | None
    avatar_url: str | None
    date_of_birth: date | None
    gender: str | None
    city: str | None
    region: str | None
    allow_notifications: bool
    discount_notifications: bool
    store_notifications: bool
    vendor_order_notifications: bool
    vendor_notify_orders: bool
    vendor_notify_inventory: bool
    vendor_notify_reviews: bool
    vendor_notify_payouts: bool
    system_notifications: bool
    location_notifications: bool
    location_updates: bool
    personalization_enabled: bool
    analytics_enabled: bool
    role: UserRole
    admin_permission: str | None = None
    roles: list[str]
    vendor_status: VendorStatus
    vendor_id: str | None
    vendor_rejection_reason: str | None
    #: Why selling was stopped, when an admin left a note. Null means no
    #: reason was recorded, not that there was none -- the copy has to say
    #: so rather than imply an explanation is waiting.
    vendor_suspension_reason: str | None = None
    is_active: bool
    is_verified: bool
    phone_verified: bool
    last_login_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AuthToken(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserRead


class LogoutRequest(BaseModel):
    #: Sent by the rider app: this rider is also done taking offers.
    rider_offline: bool = False


class LogoutResponse(BaseModel):
    message: str


class MessageResponse(BaseModel):
    message: str
