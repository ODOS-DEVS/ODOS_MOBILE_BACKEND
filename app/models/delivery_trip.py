"""A trip: the list of stops one rider makes.

A Delivery is one shop's package on its way to one shopper, with its own pickup
code, settlement and rider pay. A trip joins several of them for one rider:

* `combined`  one order from several shops, delivered in one visit;
* `day`       a rider's whole day: many orders, collected first, then delivered
              one after another.

A delivery without a trip is simply a trip of one, and nothing about it changed.
The trip holds what belongs to the whole (route, total pay, who is asked); the
deliveries hold the facts. `trip_service` keeps the two in step.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import Date, DateTime, Float, ForeignKey, Index, Integer, Numeric, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

TRIP_COMBINED = "combined"
TRIP_DAY = "day"

#: Waiting for shops or a rider; a day run put to one rider; under way; over.
TRIP_WAITING = "waiting"
TRIP_OFFERED = "offered"
TRIP_ACTIVE = "active"
TRIP_DONE = "done"
TRIP_CANCELLED = "cancelled"

BOOKED = "booked"
BOOKING_RUNNING = "running"
BOOKING_NO_RUN = "no_run"
BOOKING_CANCELLED = "cancelled"


class DeliveryTrip(Base):
    __tablename__ = "delivery_trips"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, default=TRIP_WAITING, server_default=TRIP_WAITING, index=True
    )
    #: Combined trips only.
    order_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("orders.id", ondelete="CASCADE"), nullable=True, index=True
    )
    #: Who carries it; for a day run also who it is being put to.
    courier_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("couriers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    zone_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("delivery_zones.id", ondelete="SET NULL"), nullable=True, index=True
    )
    #: Day runs only: which day, and until when the rider may answer.
    run_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    respond_by: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Riders who said no to this run, so it isn't put to them again.
    declined_courier_ids: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    #: The whole route by road, shop to shop to door.
    distance_km: Mapped[float | None] = mapped_column(Numeric(7, 2, asdecimal=False), nullable=True)
    rider_pay_amount: Mapped[float | None] = mapped_column(Numeric(10, 2, asdecimal=False), nullable=True)
    rider_pay_breakdown: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class DayBooking(Base):
    """A rider saying "I'll ride in this area on this day"."""

    __tablename__ = "delivery_day_bookings"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    courier_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("couriers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    zone_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("delivery_zones.id", ondelete="CASCADE"), nullable=False
    )
    run_date: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default=BOOKED, server_default=BOOKED)
    trip_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("delivery_trips.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index(
            "uq_day_bookings_one_per_day", "courier_id", "run_date", unique=True,
            postgresql_where=text("status <> 'cancelled'"),
        ),
        Index("ix_day_bookings_zone_day", "zone_id", "run_date"),
    )


class RiderAlert(Base):
    """A rider asking ODOS for help: danger, or a breakdown with packages on
    board. Stays open until someone at ODOS closes it."""

    __tablename__ = "rider_alerts"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    courier_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("couriers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: danger | breakdown
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    delivery_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("deliveries.id", ondelete="SET NULL"), nullable=True
    )
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    #: Breakdown: who ODOS sent, and the code the first rider reads out to them.
    rescue_courier_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("couriers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    code_cipher: Mapped[str | None] = mapped_column(String(255), nullable=True)
    code_failed_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(
        String(10), nullable=False, default="open", server_default="open", index=True
    )
    closed_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
