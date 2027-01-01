"""Delivery zones (what riders are paid) and vendor rider invitations.

A zone is a circle on the map with rider pay rates. It answers one question:
what does a rider earn for a delivery collected inside it. It is deliberately
NOT what the shopper pays -- that is DeliverySettings / the store's own fees,
and the two are kept apart so changing rider pay never reprices a basket.

Every string-valued state here is a String column guarded by a CHECK
constraint in the migration, not a native Postgres enum. See the note at the
top of app/models/delivery.py for why.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

INVITE_PENDING = "pending"
INVITE_ACCEPTED = "accepted"
INVITE_REVOKED = "revoked"
INVITE_DECLINED = "declined"


class DeliveryZone(Base):
    __tablename__ = "delivery_zones"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    region: Mapped[str | None] = mapped_column(String(120), nullable=True)
    city: Mapped[str | None] = mapped_column(String(120), nullable=True)
    center_latitude: Mapped[float] = mapped_column(Float, nullable=False)
    center_longitude: Mapped[float] = mapped_column(Float, nullable=False)
    radius_km: Mapped[float] = mapped_column(Numeric(6, 2, asdecimal=False), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    #: Used for a pickup no active zone contains. At most one active default.
    is_default: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    rider_base_pay: Mapped[float] = mapped_column(Numeric(10, 2, asdecimal=False), nullable=False)
    rider_per_km: Mapped[float] = mapped_column(Numeric(10, 2, asdecimal=False), nullable=False)
    rider_min_pay: Mapped[float] = mapped_column(Numeric(10, 2, asdecimal=False), nullable=False)
    busy_bonus: Mapped[float] = mapped_column(
        Numeric(10, 2, asdecimal=False), nullable=False, default=0, server_default="0"
    )
    busy_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    #: Added for every shop after the first on a trip that collects from several.
    extra_shop_pay: Mapped[float] = mapped_column(
        Numeric(10, 2, asdecimal=False), nullable=False, default=3, server_default="3"
    )
    # --- My day: a rider's run in this zone --------------------------------
    day_runs_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )
    day_start_pay: Mapped[float] = mapped_column(
        Numeric(10, 2, asdecimal=False), nullable=False, default=20, server_default="20"
    )
    day_per_order: Mapped[float] = mapped_column(
        Numeric(10, 2, asdecimal=False), nullable=False, default=5, server_default="5"
    )
    #: The least a run pays, however short it turns out.
    day_min_pay: Mapped[float] = mapped_column(
        Numeric(10, 2, asdecimal=False), nullable=False, default=70, server_default="70"
    )
    #: Fewer orders than this and no run opens: they go out one by one.
    day_min_orders: Mapped[int] = mapped_column(Integer, nullable=False, default=4, server_default="4")
    #: Heavy rain or trouble: no new fast deliveries are sold here.
    fast_paused: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    pause_reason: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_delivery_zones_one_active_default",
            "is_default",
            unique=True,
            postgresql_where=text("is_active AND is_default"),
        ),
    )


class VendorRiderInvite(Base):
    """A shop vouching for a rider before they sign up.

    When someone applies in the rider app with a phone that matches a pending
    invite, they are asked whether they want to ride for this shop. If they say
    yes and the phone is verified, the application is approved on the spot --
    the shop has already done the vetting an admin would otherwise do. If they
    say no, they apply to ODOS like anyone else.
    """

    __tablename__ = "vendor_rider_invites"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    vendor_id: Mapped[str] = mapped_column(
        String(50), ForeignKey("stores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    full_name: Mapped[str] = mapped_column(String(160), nullable=False)
    #: Local 10-digit form (app.core.phone.normalize_ghana_phone).
    phone_number: Mapped[str] = mapped_column(String(30), nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, default=INVITE_PENDING, server_default=INVITE_PENDING
    )
    accepted_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index(
            "uq_vendor_rider_invites_pending_phone",
            "vendor_id",
            "phone_number",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )
