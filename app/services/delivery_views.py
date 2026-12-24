"""What the shopper and the shop see of an ODOS delivery.

Each handover code is shown only to its holder and only while it is useful:
the shop's pickup code from the moment a rider holds the delivery until it is
collected; the shopper's drop-off code from collection until handover. The
rider-facing serializers live in courier_controller and never call these.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Courier, Delivery, DeliveryStatus, Order, User
from app.services import delivery_codes as codes
from app.services.delivery_steps import public_step_label
from app.services.delivery_zone_service import road_distance_km

S = DeliveryStatus

#: Rider's phone is shared with the shopper only while heading to them.
RIDER_PHONE_TO_SHOPPER = frozenset(
    {
        S.PICKED_UP.value,
        S.EN_ROUTE_TO_CUSTOMER.value,
        S.ARRIVED_AT_CUSTOMER.value,
        S.DELIVERY_VERIFICATION.value,
    }
)
#: Average urban speed for the ETA, in km per minute (~24 km/h).
_KM_PER_MINUTE = 0.4


def _first_name(full_name: str | None) -> str | None:
    return (full_name or "").strip().split(" ")[0] or None


def _eta_minutes(delivery: Delivery, courier: Courier | None) -> int | None:
    if delivery.status not in (S.PICKED_UP.value, S.EN_ROUTE_TO_CUSTOMER.value):
        return None
    if courier is None or courier.current_latitude is None or courier.current_longitude is None:
        return None
    km = road_distance_km(
        courier.current_latitude,
        courier.current_longitude,
        delivery.dropoff_latitude,
        delivery.dropoff_longitude,
    )
    if km is None:
        return None
    return max(1, round(float(km) / _KM_PER_MINUTE))


def _latest_per_store(db: Session, order: Order) -> dict[str | None, Delivery]:
    """Per store: the latest delivery that wasn't cancelled, else the latest."""
    rows = db.scalars(
        select(Delivery)
        .where(Delivery.order_id == order.id)
        .order_by(Delivery.created_at.desc(), Delivery.id.desc())
    ).all()
    chosen: dict[str | None, Delivery] = {}
    for delivery in rows:
        current = chosen.get(delivery.vendor_id)
        if current is None or (current.status == S.CANCELLED.value and delivery.status != S.CANCELLED.value):
            chosen[delivery.vendor_id] = delivery
    return chosen


def attach_shopper_deliveries(db: Session, order: Order, viewer: User) -> None:
    """Set `package.delivery` (ShopperPackageDeliveryRead) on each package of
    the viewer's own order. The code is only ever attached for the owner."""
    from app.schemas.order import ShopperPackageDeliveryRead

    is_owner = order.user_id == viewer.id
    packages = list(order.packages or [])
    if not packages:
        return
    chosen = _latest_per_store(db, order)
    if not chosen:
        return
    for package in packages:
        delivery = chosen.get(package.store_id)
        if delivery is None and len(packages) == 1 and len(chosen) == 1:
            delivery = next(iter(chosen.values()))
        if delivery is None:
            continue
        courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
        rider = db.get(User, courier.user_id) if courier else None
        package.delivery = ShopperPackageDeliveryRead(
            status=delivery.status,
            step_label=public_step_label(delivery.status),
            rider_first_name=_first_name(rider.full_name) if rider else None,
            vehicle_type=getattr(courier.vehicle_type, "value", courier.vehicle_type) if courier else None,
            rider_phone=(
                rider.phone_number if rider and delivery.status in RIDER_PHONE_TO_SHOPPER else None
            ),
            dropoff_code=codes.dropoff_code_for_holder(db, delivery) if is_owner else None,
            eta_minutes=_eta_minutes(delivery, courier),
        )


def vendor_code_fields(db: Session, delivery: Delivery) -> dict:
    """pickup_code (only in its window) and pickup attempts left, for the
    shop's own order view."""
    return {
        "pickup_code": codes.pickup_code_for_holder(delivery),
        "code_attempts_left": (
            codes.attempts_left(delivery.pickup_code_failed_attempts)
            if delivery.status in codes.PICKUP_CODE_VISIBLE
            else None
        ),
    }
