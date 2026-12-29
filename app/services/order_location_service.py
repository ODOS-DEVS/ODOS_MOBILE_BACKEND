"""A map pin added to an order that went out with only a written address.

Once a rider has the delivery its pin can be added but not moved: a shopper
who could move it would be sending the rider somewhere they never agreed to.
The rider's pay follows the same line, and stays as it was accepted.
"""

from __future__ import annotations

import uuid

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.controllers.courier_controller import DROPOFF_REVEALED
from app.models import TERMINAL_STATUSES, Delivery, DeliveryOffer, DeliveryStatus, Order, Store, User
from app.services.delivery_notifications import tell_rider_pin_added
from app.services.delivery_realtime import queue_offered, queue_status_changed
from app.services.delivery_zone_service import reprice_before_a_rider_takes_it, road_distance_km
from app.services.distance_pricing import distance_terms
from app.services.trip_service import price_combined, trip_of

_CLOSED = frozenset({"cancelled", "refunded", "expired", "payment_failed", "delivered"})
#: The rider is on the way back to the shop, so the address no longer matters.
_GOING_BACK = frozenset({DeliveryStatus.RETURN_REQUIRED.value, DeliveryStatus.RETURNING_TO_VENDOR.value})


def set_order_location(
    db: Session, user: User, order_id: uuid.UUID, latitude: float, longitude: float
) -> None:
    # The order first, then its deliveries: the order a claim takes them in.
    order = db.scalar(
        select(Order).where(Order.id == order_id, Order.user_id == user.id).with_for_update()
    )
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found.")
    if order.status in _CLOSED or order.delivery_status == "delivered":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This order is finished, so it doesn't need a location."
        )

    deliveries = db.scalars(
        select(Delivery)
        .where(Delivery.order_id == order.id, Delivery.status.not_in(TERMINAL_STATUSES | _GOING_BACK))
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    if any(d.courier_id is not None and d.dropoff_latitude is not None for d in deliveries):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A rider already has your location. Call them if they need to go somewhere else.",
        )

    _refuse_another_price(db, order, latitude, longitude)
    order.address_latitude, order.address_longitude = latitude, longitude
    for delivery in deliveries:
        delivery.dropoff_latitude, delivery.dropoff_longitude = latitude, longitude
        if delivery.courier_id is None:
            trip = trip_of(db, delivery)
            if trip is None:
                reprice_before_a_rider_takes_it(db, delivery)
            elif trip.kind == "combined" and delivery is deliveries[-1]:
                price_combined(db, trip)
            _show_new_price(db, delivery)
        elif delivery.status in DROPOFF_REVEALED:
            # Until they've collected the package, the address isn't theirs to know.
            queue_status_changed(db, delivery, delivery.status, delivery.status)
            tell_rider_pin_added(db, delivery)
    db.commit()


def _refuse_another_price(db: Session, order: Order, latitude: float, longitude: float) -> None:
    """Delivery was paid for by distance, so the pin may move within what was
    paid. `deliver_on` is only set on orders priced that way."""
    old = (order.address_latitude, order.address_longitude)
    terms = distance_terms(db)
    if order.deliver_on is None or terms is None or None in old:
        return
    shops = [
        (store.latitude, store.longitude)
        for store in db.scalars(select(Store).where(Store.id.in_([p.store_id for p in order.packages if p.store_id])))
        if store.latitude is not None and store.longitude is not None
    ]
    if not shops:
        return

    def price(door) -> float | None:
        return terms.price(max(float(road_distance_km(*shop, *door)) for shop in shops), order.delivery_method)

    before, after = price(old), price((latitude, longitude))
    if after is None or (before is not None and after > before):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "That place is farther than the delivery you paid for. Cancel this order and order again to "
                "that address, or message the shop."
            ),
        )


def set_receiver(db: Session, user: User, order_id: uuid.UUID, name: str | None) -> None:
    order = db.scalar(select(Order).where(Order.id == order_id, Order.user_id == user.id).with_for_update())
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That order was not found.")
    if order.status in _CLOSED or order.delivery_status == "delivered":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This order is finished.")
    order.receiver_name = name
    for delivery in db.scalars(select(Delivery).where(Delivery.order_id == order.id, Delivery.courier_id.is_not(None))):
        if delivery.status in DROPOFF_REVEALED:
            queue_status_changed(db, delivery, delivery.status, delivery.status)
    db.commit()


def _show_new_price(db: Session, delivery: Delivery) -> None:
    """Riders looking at the offer see the new pay without their phones ringing again."""
    offer = db.scalar(
        select(DeliveryOffer).where(DeliveryOffer.delivery_id == delivery.id, DeliveryOffer.status == "open")
    )
    if offer is not None:
        queue_offered(db, offer, again=True)
