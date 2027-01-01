"""Delivery zones, distance, and what a rider is paid.

Rider pay = max(min_pay, base_pay + per_km x distance_km) + busy_bonus (when the
zone's busy switch is on). Distance is the straight line between pickup and
drop-off times a 1.3 road factor -- Accra's roads are not straight lines, and a
straight-line rate systematically underpays the rider.

The figure is computed once, when the delivery is created, and frozen on the
row (`deliveries.rider_pay_amount` + `rider_pay_breakdown`). An admin editing a
zone afterwards changes the rate for new deliveries only: a rider must never
see the price of a job they already took move under them.

All arithmetic is Decimal, quantized to pesewas with ROUND_HALF_UP, and only
converted to float at the boundary -- the same convention as
app/schemas/money.py and finance_math.py. Floats are never added together.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Delivery, DeliveryZone, Store
from app.models.account import SavedAddress

#: Straight line -> road distance. Deliberately a constant, not a setting: it
#: changes what every rider is paid, so changing it should be a reviewed commit.
ROAD_FACTOR = Decimal("1.3")
EARTH_RADIUS_KM = 6371.0088

_CENT = Decimal("0.01")


def money(value: object) -> Decimal:
    return Decimal(str(value if value is not None else 0)).quantize(_CENT, rounding=ROUND_HALF_UP)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def road_distance_km(
    pickup_lat: float | None,
    pickup_lng: float | None,
    dropoff_lat: float | None,
    dropoff_lng: float | None,
) -> Decimal | None:
    """Haversine x road factor, to 2 dp. None when either end has no pin."""
    if None in (pickup_lat, pickup_lng, dropoff_lat, dropoff_lng):
        return None
    straight = Decimal(str(haversine_km(pickup_lat, pickup_lng, dropoff_lat, dropoff_lng)))
    return (straight * ROAD_FACTOR).quantize(_CENT, rounding=ROUND_HALF_UP)


# --------------------------------------------------------------------------
# Zones
# --------------------------------------------------------------------------


def zone_contains(zone: DeliveryZone, latitude: float, longitude: float) -> bool:
    return haversine_km(zone.center_latitude, zone.center_longitude, latitude, longitude) <= float(
        zone.radius_km
    )


def active_default_zone(db: Session) -> DeliveryZone | None:
    return db.scalar(
        select(DeliveryZone).where(DeliveryZone.is_active.is_(True), DeliveryZone.is_default.is_(True))
    )


def resolve_zone(db: Session, latitude: float | None, longitude: float | None) -> DeliveryZone | None:
    """The active zone whose circle holds the pickup point, nearest centre
    first; otherwise the active default zone; otherwise None."""
    if latitude is not None and longitude is not None:
        containing = [
            (haversine_km(zone.center_latitude, zone.center_longitude, latitude, longitude), zone)
            for zone in db.scalars(select(DeliveryZone).where(DeliveryZone.is_active.is_(True))).all()
            if zone_contains(zone, latitude, longitude)
        ]
        if containing:
            containing.sort(key=lambda pair: (pair[0], str(pair[1].id)))
            return containing[0][1]
    return active_default_zone(db)


def odos_delivery_available(db: Session, store: Store) -> bool:
    """Can this shop hand its deliveries to ODOS riders at all?

    Needs the courier product switched on (`COURIER_DISPATCH_ENABLED`, the same
    master switch the per-order "request an ODOS rider" action obeys) and a zone
    that would price a pickup from this shop: one covering its pin, or a
    default zone.
    """
    if not settings.courier_dispatch_enabled:
        return False
    if store.latitude is not None and store.longitude is not None:
        for zone in db.scalars(select(DeliveryZone).where(DeliveryZone.is_active.is_(True))).all():
            if zone_contains(zone, store.latitude, store.longitude):
                return True
    return active_default_zone(db) is not None


# --------------------------------------------------------------------------
# Pay
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RiderPayQuote:
    zone: DeliveryZone | None
    distance_km: Decimal | None
    amount: Decimal | None
    breakdown: dict | None


def compute_rider_pay(zone: DeliveryZone | None, distance_km: Decimal | None) -> RiderPayQuote:
    """Price one delivery against one zone.

    With no zone there is no rate card, so no pay (None) -- the admin views flag
    that. With a zone but no distance (a drop-off with no map pin), the distance
    part is zero and the zone minimum carries it; the breakdown records
    `distance_known: false` so nobody mistakes that for a measured run.
    """
    if zone is None:
        return RiderPayQuote(zone=None, distance_km=distance_km, amount=None, breakdown=None)

    base = money(zone.rider_base_pay)
    per_km = money(zone.rider_per_km)
    minimum = money(zone.rider_min_pay)
    km = distance_km if distance_km is not None else Decimal("0")
    # The customer's pin is whatever the customer says it is, so a wrong one, or
    # one put in the next region on purpose, must not set the pay on its own.
    furthest = Decimal(str(settings.rider_pay_max_km))
    capped = km > furthest
    km = min(km, furthest)
    distance_part = (per_km * km).quantize(_CENT, rounding=ROUND_HALF_UP)
    subtotal = base + distance_part
    top_up = max(Decimal("0.00"), minimum - subtotal)
    bonus = money(zone.busy_bonus) if zone.busy_active else Decimal("0.00")
    amount = (subtotal + top_up + bonus).quantize(_CENT, rounding=ROUND_HALF_UP)

    breakdown = {
        "zone": zone.name,
        "zone_id": str(zone.id),
        "distance_km": float(distance_km) if distance_km is not None else None,
        "distance_known": distance_km is not None,
        "distance_capped": capped,
        "base": float(base),
        "per_km": float(per_km),
        "distance": float(distance_part),
        "minimum": float(minimum),
        "minimum_top_up": float(top_up),
        "bonus": float(bonus),
        "total": float(amount),
    }
    return RiderPayQuote(zone=zone, distance_km=distance_km, amount=amount, breakdown=breakdown)


def quote(
    db: Session,
    *,
    pickup_latitude: float | None,
    pickup_longitude: float | None,
    dropoff_latitude: float | None,
    dropoff_longitude: float | None,
) -> RiderPayQuote:
    zone = resolve_zone(db, pickup_latitude, pickup_longitude)
    distance = road_distance_km(pickup_latitude, pickup_longitude, dropoff_latitude, dropoff_longitude)
    return compute_rider_pay(zone, distance)


def dropoff_pin_for_order(db: Session, order) -> tuple[float | None, float | None]:
    """Best available map pin for an order's drop-off.

    The pin taken at checkout when there is one. Older orders have only the typed
    address, so for those this looks for the shopper's saved address with the
    same street and city. A guess is never invented: no match means no pin, and
    pay falls back to the zone minimum.
    """
    if order.address_latitude is not None and order.address_longitude is not None:
        return order.address_latitude, order.address_longitude
    if order.user_id is None:
        return None, None
    row = db.execute(
        select(SavedAddress.latitude, SavedAddress.longitude)
        .where(
            SavedAddress.user_id == order.user_id,
            SavedAddress.latitude.is_not(None),
            SavedAddress.longitude.is_not(None),
            SavedAddress.street == order.address_street,
            SavedAddress.city == order.address_city,
        )
        .order_by(SavedAddress.updated_at.desc())
        .limit(1)
    ).first()
    if row is None:
        return None, None
    return row[0], row[1]


def reprice_before_a_rider_takes_it(db: Session, delivery: Delivery) -> None:
    """A pin added while the delivery still waits for a rider: nobody has agreed
    to a price yet, so the pay is worked out again with the real distance."""
    if delivery.courier_id is not None:
        return
    delivery.rider_pay_amount = None
    delivery.rider_pay_breakdown = None
    freeze_rider_pay(db, delivery)


def freeze_rider_pay(db: Session, delivery: Delivery) -> None:
    """Resolve zone, distance and pay for a new delivery and store them.

    Called once from create_delivery_for_order. Idempotent in the sense that
    matters: a delivery that already carries a pay figure is left alone, so a
    zone edit never reaches an existing delivery.
    """
    if delivery.rider_pay_amount is not None or delivery.rider_pay_breakdown is not None:
        return
    result = quote(
        db,
        pickup_latitude=delivery.pickup_latitude,
        pickup_longitude=delivery.pickup_longitude,
        dropoff_latitude=delivery.dropoff_latitude,
        dropoff_longitude=delivery.dropoff_longitude,
    )
    delivery.zone_id = result.zone.id if result.zone else None
    delivery.distance_km = float(result.distance_km) if result.distance_km is not None else None
    delivery.rider_pay_amount = float(result.amount) if result.amount is not None else None
    delivery.rider_pay_breakdown = result.breakdown
