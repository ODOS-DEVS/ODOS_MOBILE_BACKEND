"""What the shopper and the shop see of an ODOS delivery.

Each handover code is shown only to its holder and only while it is useful:
the shop's pickup code from the moment a rider holds the delivery until it is
collected; the shopper's drop-off code from collection until handover. The
rider-facing serializers live in courier_controller and never call these.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Courier, Delivery, DeliveryStatus, Order, OrderPackage, Store, User
from app.services import delivery_codes as codes
from app.services.delivery_steps import public_step_label
from app.services.delivery_tracking_service import eta_minutes_without_calling

S = DeliveryStatus

#: Rider's phone is shared with the shopper only while bringing their order,
#: which includes standing outside unable to reach them.
RIDER_PHONE_TO_SHOPPER = frozenset(
    {
        S.PICKED_UP.value,
        S.EN_ROUTE_TO_CUSTOMER.value,
        S.ARRIVED_AT_CUSTOMER.value,
        S.DELIVERY_VERIFICATION.value,
        S.CUSTOMER_UNAVAILABLE.value,
    }
)


def _first_name(full_name: str | None) -> str | None:
    return (full_name or "").strip().split(" ")[0] or None


def _newest_first(*where):
    return select(Delivery).where(*where).order_by(Delivery.created_at.desc(), Delivery.id.desc())


def _supersedes(delivery: Delivery, current: Delivery | None) -> bool:
    """Walking newest first: keep the latest that wasn't cancelled, else the latest."""
    return current is None or (
        current.status == S.CANCELLED.value and delivery.status != S.CANCELLED.value
    )


def _latest_per_store(db: Session, order: Order) -> dict[str | None, Delivery]:
    chosen: dict[str | None, Delivery] = {}
    for delivery in db.scalars(_newest_first(Delivery.order_id == order.id)).all():
        if _supersedes(delivery, chosen.get(delivery.vendor_id)):
            chosen[delivery.vendor_id] = delivery
    return chosen


def deliveries_by_package(db: Session, order: Order) -> list[tuple[OrderPackage, Delivery]]:
    """Each package an ODOS delivery exists for, with that delivery."""
    packages = list(order.packages or [])
    chosen = _latest_per_store(db, order) if packages else {}
    pairs = []
    for package in packages:
        delivery = chosen.get(package.store_id)
        if delivery is None and len(packages) == 1 and len(chosen) == 1:
            delivery = next(iter(chosen.values()))
        if delivery is not None:
            pairs.append((package, delivery))
    return pairs


def latest_delivery_for_vendor(db: Session, vendor: User, order_id) -> Delivery | None:
    """The delivery collecting from this vendor's own shop on this order."""
    own_shops = select(Store.id).where(Store.vendor_user_id == vendor.id)
    chosen: Delivery | None = None
    for delivery in db.scalars(
        _newest_first(Delivery.order_id == order_id, Delivery.vendor_id.in_(own_shops))
    ).all():
        if _supersedes(delivery, chosen):
            chosen = delivery
    return chosen


def attach_shopper_deliveries(db: Session, order: Order, viewer: User) -> None:
    """Set `package.delivery` (ShopperPackageDeliveryRead) on each package of
    the viewer's own order. The code is only ever attached for the owner."""
    from app.schemas.order import ShopperPackageDeliveryRead
    from app.services.package_handover_service import code_for_shopper, is_waiting

    is_owner = order.user_id == viewer.id
    for package in order.packages:
        if is_owner and is_waiting(order, package):
            package.handover_code = code_for_shopper(order, package)
            package.handover_code_locked = package.handover_code is None
    for package, delivery in deliveries_by_package(db, order):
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
            dropoff_code_locked=is_owner and codes.dropoff_code_is_locked(db, delivery),
            eta_minutes=eta_minutes_without_calling(delivery, courier),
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
