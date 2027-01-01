"""In-app notification + push for riders and vendors about delivery work.

One place so every rider-facing message is written the same way: the event is
recorded first (it is the durable part), the push is best effort, goes out
after the commit and is never allowed to fail the action that caused it.
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.models import User
from app.services.delivery_realtime import queue_push
from app.services.push_service import build_push_data

logger = logging.getLogger(__name__)


def notify_user(
    db: Session,
    user: User | None,
    *,
    kind: str,
    title: str,
    body: str,
    icon: str = "bicycle-outline",
    accent: str = "neutral",
    action_label: str | None = None,
    route_type: str | None = None,
    route_target_id: str | None = None,
    push_type: str | None = None,
    extra: dict | None = None,
) -> None:
    if user is None:
        return
    try:
        from app.controllers.notification_controller import create_notification_event

        event = create_notification_event(
            db,
            user,
            kind=kind,
            title=title,
            body=body,
            icon=icon,
            accent=accent,
            action_label=action_label,
            route_type=route_type,
            route_target_id=route_target_id,
        )
    except Exception:
        logger.exception("Could not record %s notification for user %s", kind, user.id)
        return
    try:
        if user.expo_push_token and user.allow_notifications:
            queue_push(
                db,
                user,
                title=title,
                body=body,
                data=build_push_data(
                    push_type=push_type or kind,
                    route_type=route_type,
                    route_target_id=route_target_id,
                    notification_event=event,
                    extra=extra,
                ),
            )
    except Exception:
        logger.exception("Could not push %s to user %s", kind, user.id)


# --------------------------------------------------------------------------
# The shopper and the shop, as a delivery moves
# --------------------------------------------------------------------------
# What is already said elsewhere is not repeated here: collecting the package
# sends the shopper their delivery code, a photo drop-off tells them they were
# missed, and completing the delivery says it arrived. No body below ever
# carries a code or an address.


def _first_name(user: User | None, fallback: str) -> str:
    return ((user.full_name or "").strip().split(" ")[0] if user else "") or fallback


def _rider(db: Session, delivery) -> User | None:
    from app.models import Courier

    courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
    return db.get(User, courier.user_id) if courier else None


def _order(db: Session, delivery):
    from app.models import Order

    return delivery.order or db.get(Order, delivery.order_id)


def _tell_shopper(db: Session, delivery, *, kind: str, title: str, body: str, accent: str = "info",
                  icon: str = "bicycle-outline") -> None:
    order = _order(db, delivery)
    if order is None or order.user_id is None:
        return
    notify_user(
        db, db.get(User, order.user_id), kind=kind, title=title, body=body, icon=icon,
        accent=accent, action_label="Track order", route_type="order", route_target_id=str(order.id),
    )


def _tell_vendor(db: Session, delivery, *, title: str, body: str, accent: str) -> None:
    from app.models import Store

    store = db.get(Store, delivery.vendor_id) if delivery.vendor_id else None
    if store is None or not store.vendor_user_id:
        return
    notify_user(
        db, db.get(User, store.vendor_user_id), kind="vendor_order_update", title=title, body=body,
        accent=accent, action_label="View order", route_type="vendor_order",
        route_target_id=str(delivery.order_id),
    )


def tell_rider_found(db: Session, delivery, *, shopper: bool = True) -> None:
    """A rider took it, by claiming or by ODOS assigning them. On a trip the shops
    each hear it and the shopper once."""
    order = _order(db, delivery)
    if order is None:
        return
    first = _first_name(_rider(db, delivery), "A rider")
    _tell_vendor(
        db, delivery, title="A rider is on the way", accent="success",
        body=(
            f"{first} is collecting order #{order.order_number}. Open the order for the pickup "
            "code and give it to the rider when you hand over the package."
        ),
    )
    if not shopper:
        return
    _tell_shopper(
        db, delivery, kind="delivery_rider_assigned", title="You have a rider",
        body=(
            f"{first} is going to {delivery.pickup_name or 'the shop'} to collect "
            f"order #{order.order_number}."
        ),
    )


def tell_no_rider(db: Session, delivery) -> None:
    """Every rider let the offer run out. It now waits for the shop or for
    ODOS, and neither would see that on their own."""
    from app.services import trip_service as trips
    from app.services.delivery_ops_monitor_service import _admin_users

    order = _order(db, delivery)
    job = trips.job_of(db, delivery)
    # A shop on a combined trip can't take its part out alone.
    choice = "Ask for an ODOS rider again." if len(job) > 1 else "Ask for an ODOS rider again, or deliver it yourself."
    for each in job:
        _tell_vendor(
            db, each, title="No rider has taken this order", accent="warning",
            body=f"Order #{_order(db, each).order_number} is still at your shop. {choice}",
        )
    for admin in _admin_users(db):
        notify_user(
            db, admin, kind="delivery_unclaimed", title="A delivery has no rider", accent="warning",
            body=f"No rider took order #{order.order_number} from {delivery.pickup_name or 'the shop'}. Assign one.",
            action_label="Open delivery", route_type="order", route_target_id=str(order.id),
        )


def tell_rider_called_off(db: Session, delivery) -> None:
    _tell_vendor(
        db, delivery, title="ODOS isn't collecting this order", accent="warning",
        body=(
            f"The ODOS rider for order #{_order(db, delivery).order_number} was called off. The order is still "
            "open: send it out yourself or ask for a rider again."
        ),
    )


def tell_vendor_rider_arrived(db: Session, delivery) -> None:
    order = _order(db, delivery)
    first = _first_name(_rider(db, delivery), "The rider")
    _tell_vendor(
        db, delivery, title="Your rider is here", accent="success",
        body=f"{first} is at your shop for order #{order.order_number}. Hand over the package and give them the pickup code.",
    )


def tell_shopper_nearby(db: Session, delivery) -> None:
    first = _first_name(_rider(db, delivery), "Your rider")
    _tell_shopper(
        db, delivery, kind="delivery_rider_nearby", title="Your rider is close",
        body=f"{first} is almost there with order #{_order(db, delivery).order_number}. Have your delivery code ready.",
    )


def tell_shopper_arrived(db: Session, delivery) -> None:
    first = _first_name(_rider(db, delivery), "Your rider")
    _tell_shopper(
        db, delivery, kind="delivery_rider_arrived", title="Your rider has arrived", accent="success",
        body=f"{first} is outside with order #{_order(db, delivery).order_number}. Give them your delivery code once you have it.",
    )


def tell_shopper_missed(db: Session, delivery) -> None:
    _tell_shopper(
        db, delivery, kind="delivery_customer_unavailable", title="Your rider couldn't reach you",
        accent="warning", icon="call-outline",
        body=f"The rider for order #{_order(db, delivery).order_number} is at your address but couldn't reach you. Please check your phone.",
    )


def tell_shopper_failed(db: Session, delivery) -> None:
    _tell_shopper(
        db, delivery, kind="delivery_failed", title="Your delivery didn't go through",
        accent="warning", icon="alert-circle-outline",
        body=f"Order #{_order(db, delivery).order_number} is going back to {delivery.pickup_name or 'the shop'}. You can choose another time or, once it's back, cancel for a refund.",
    )


def tell_shopper_back_at_shop(db: Session, delivery) -> None:
    _tell_shopper(
        db, delivery, kind="delivery_returned", title="Your order is back at the shop",
        accent="warning", icon="storefront-outline",
        body=(
            f"Order #{_order(db, delivery).order_number} is back at {delivery.pickup_name or 'the shop'}. "
            "Open your order to have it sent again or cancel for a refund."
        ),
    )


def tell_vendor_delivered(db: Session, delivery) -> None:
    order = _order(db, delivery)
    _tell_vendor(
        db, delivery, title="Delivered", accent="success",
        body=f"Order #{order.order_number} is with the customer.",
    )


def tell_vendor_coming_back(db: Session, delivery) -> None:
    order = _order(db, delivery)
    _tell_vendor(
        db, delivery, title="A package is coming back", accent="warning",
        body=(
            f"Order #{order.order_number} couldn't be delivered, so the rider is bringing it back. "
            "Open the order and confirm the return when you have the package."
        ),
    )


def tell_rider_pin_added(db: Session, delivery) -> None:
    order = _order(db, delivery)
    notify_user(
        db, _rider(db, delivery), kind="courier_delivery_pinned", title="The customer added their location",
        body=f"Order #{order.order_number} is now on your map.",
        icon="location-outline", accent="info", action_label="Open delivery",
        route_type="courier_delivery", route_target_id=str(delivery.id),
    )


def tell_rider_return_confirmed(db: Session, delivery, *, earned: float | None = None) -> None:
    order = _order(db, delivery)
    pay = f" GH₵{earned:.2f} for the trip is in your ODOS wallet." if earned else ""
    notify_user(
        db, _rider(db, delivery), kind="courier_return_confirmed", title="Return confirmed",
        body=f"Order #{order.order_number} is back at {delivery.pickup_name or 'the shop'}.{pay} You can take another delivery.",
        accent="success", action_label="View delivery", route_type="courier_delivery",
        route_target_id=str(delivery.id),
    )
