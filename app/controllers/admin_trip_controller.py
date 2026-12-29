"""Staff view of trips with several packages, riders' days, and riders in trouble."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.controllers.admin_delivery_controller import _audit
from app.models import Courier, DayBooking, Delivery, DeliveryStatus, DeliveryTrip, DeliveryZone, RiderAlert, User
from app.models.delivery_trip import BOOKING_CANCELLED
from app.schemas.admin_delivery import (
    DayBookingItem,
    Ref,
    RiderAlertItem,
    RiderRef,
    TripBoard,
    TripItem,
    TripPackage,
)
from app.services import rider_help_service, trip_service
from app.services.delivery_service import ACCRA_TZ

RECENT = timedelta(days=2)


def _rider(db: Session, courier_id: uuid.UUID | None) -> RiderRef | None:
    courier = db.get(Courier, courier_id) if courier_id else None
    if courier is None:
        return None
    user = db.get(User, courier.user_id)
    return RiderRef(courier_id=courier.id, full_name=user.full_name, phone_number=user.phone_number)


def _zone(db: Session, zone_id: uuid.UUID | None) -> Ref | None:
    zone = db.get(DeliveryZone, zone_id) if zone_id else None
    return Ref(id=str(zone.id), name=zone.name) if zone else None


def _trip(db: Session, trip: DeliveryTrip) -> TripItem:
    return TripItem(
        id=trip.id, kind=trip.kind, status=trip.status, zone=_zone(db, trip.zone_id), rider=_rider(db, trip.courier_id),
        run_date=trip.run_date, respond_by=trip.respond_by, distance_km=trip.distance_km,
        rider_pay_amount=trip.rider_pay_amount, created_at=trip.created_at,
        packages=[
            TripPackage(
                delivery_id=d.id, order_number=d.order.order_number if d.order else None, shop=d.pickup_name,
                area=d.dropoff_area, status=d.status, pickup_stop=d.pickup_stop, dropoff_stop=d.dropoff_stop,
            )
            for d in trip_service.members(db, trip)
        ],
    )


def trip_board(db: Session) -> TripBoard:
    now = datetime.now(UTC)
    today = now.astimezone(ACCRA_TZ).date()
    found = db.scalars(
        select(DeliveryTrip)
        .where(DeliveryTrip.status.not_in(("done", "cancelled")) | (DeliveryTrip.created_at >= now - RECENT))
        .order_by(DeliveryTrip.created_at.desc()).limit(100)
    ).all()
    bookings = db.scalars(
        select(DayBooking).where(DayBooking.run_date >= today, DayBooking.status != BOOKING_CANCELLED)
        .order_by(DayBooking.run_date, DayBooking.created_at)
    ).all()
    waiting = db.execute(
        select(Delivery.zone_id, Delivery.deliver_on, func.count(func.distinct(Delivery.order_id)))
        .where(Delivery.service == "day", Delivery.status == DeliveryStatus.PENDING_ASSIGNMENT.value)
        .group_by(Delivery.zone_id, Delivery.deliver_on).order_by(Delivery.deliver_on)
    ).all()
    return TripBoard(
        trips=[_trip(db, t) for t in found],
        bookings=[
            DayBookingItem(
                id=b.id, run_date=b.run_date, status=b.status, zone=_zone(db, b.zone_id), rider=_rider(db, b.courier_id)
            )
            for b in bookings
        ],
        waiting=[
            {"zone": z.name if (z := _zone(db, zone_id)) else None, "date": day, "orders": orders}
            for zone_id, day, orders in waiting
        ],
    )


def _alert(db: Session, alert: RiderAlert) -> RiderAlertItem:
    return RiderAlertItem(
        id=alert.id, kind=alert.kind, status=alert.status, rider=_rider(db, alert.courier_id),
        delivery_id=alert.delivery_id, note=alert.note, latitude=alert.latitude, longitude=alert.longitude,
        rescuer=_rider(db, alert.rescue_courier_id), created_at=alert.created_at, closed_at=alert.closed_at,
    )


def rider_alerts(db: Session) -> list[RiderAlertItem]:
    """Open ones first, then the last two days'."""
    rows = db.scalars(
        select(RiderAlert)
        .where((RiderAlert.status == "open") | (RiderAlert.created_at >= datetime.now(UTC) - RECENT))
        .order_by((RiderAlert.status == "open").desc(), RiderAlert.created_at.desc()).limit(50)
    )
    return [_alert(db, a) for a in rows]


def rescue(db: Session, admin: User, alert_id: uuid.UUID, courier_id: uuid.UUID) -> RiderAlertItem:
    alert = rider_help_service.send_rescue(db, admin, alert_id, courier_id)
    _audit(db, admin, "delivery.rescue", "rider_alert", alert.id, after={"rescue_courier_id": str(courier_id)})
    db.commit()
    return _alert(db, alert)


def close(db: Session, admin: User, alert_id: uuid.UUID) -> RiderAlertItem:
    alert = rider_help_service.close_alert(db, admin, alert_id)
    _audit(db, admin, "delivery.alert_close", "rider_alert", alert.id)
    db.commit()
    return _alert(db, alert)
