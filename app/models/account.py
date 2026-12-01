import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Boolean, DateTime, Enum, Float, ForeignKey, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

# Imported for type checking only. SQLAlchemy resolves these relationship
# targets from the string annotations at mapper-configuration time, so a
# runtime import would be both unnecessary and circular. Declaring them here
# gives type checkers and editors the real types without that cost.

if TYPE_CHECKING:
    from app.models.user import User


class PaymentMethodType(str, enum.Enum):
    CARD = "card"
    MOMO = "momo"


class SavedAddress(Base):
    __tablename__ = "saved_addresses"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    label: Mapped[str | None] = mapped_column(String(80), nullable=True)
    full_name: Mapped[str] = mapped_column(String(120), nullable=False)
    phone: Mapped[str] = mapped_column(String(30), nullable=False)
    street: Mapped[str] = mapped_column(String(255), nullable=False)
    gps_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    city: Mapped[str] = mapped_column(String(120), nullable=False)
    region: Mapped[str] = mapped_column(String(120), nullable=False)
    #: Neighbourhood, where a street name alone will not find the place --
    #: which in much of Ghana is most of the time.
    area: Mapped[str | None] = mapped_column(String(120), nullable=True)
    house_number: Mapped[str | None] = mapped_column(String(40), nullable=True)
    #: "Opposite the filling station", "behind Accra Mall". Kept separate from
    #: the map fields on purpose: a landmark is how a rider is actually
    #: directed, and it is true whether or not it exists in any map database.
    landmark: Mapped[str | None] = mapped_column(String(255), nullable=True)
    #: Anything else the rider needs -- gate codes, call-on-arrival, times.
    delivery_instructions: Mapped[str | None] = mapped_column(String(500), nullable=True)

    # --- What the map knows, kept apart from what the customer typed ------
    # Never overwrite the typed address with a geocoding result: a confident
    # match is still a guess, and the person at the door knows better than
    # the map does.
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: What the provider called this place, for showing back "is this right?"
    formatted_address: Mapped[str | None] = mapped_column(String(500), nullable=True)
    #: Provider id, so a saved pin can be re-resolved later without guessing.
    place_id: Mapped[str | None] = mapped_column(String(160), nullable=True)

    is_default: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="saved_addresses")


class SavedPaymentMethod(Base):
    __tablename__ = "saved_payment_methods"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    type: Mapped[PaymentMethodType] = mapped_column(
        Enum(
            PaymentMethodType,
            name="payment_method_type",
            values_callable=lambda values: [value.value for value in values],
        ),
        nullable=False,
    )
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    is_default: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false", nullable=False
    )
    card_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    card_last4: Mapped[str | None] = mapped_column(String(4), nullable=True)
    expiry: Mapped[str | None] = mapped_column(String(10), nullable=True)
    network: Mapped[str | None] = mapped_column(String(30), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(30), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="saved_payment_methods")
