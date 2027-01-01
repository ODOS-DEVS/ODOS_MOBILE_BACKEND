"""An ODOS delivery follows its order (decision D16, BIZ-035/036).

A Delivery and its offers were only ever moved by the courier flow. Nothing
on the order side touched them:

* BIZ-035: a cancelled, refunded order stayed in the courier pool. A courier
  could claim it and be handed the drop-off address, and a courier already
  carrying it stayed blocked from other work.
* BIZ-036: an order completed some other way (the shopper confirming, an
  admin force-deliver, a vendor dispatching it themselves) left the delivery
  live, its courier assigned, and a release could send a delivered order
  back to the pool.

Orders reach those states along a dozen paths: shopper, vendor, admin,
suspension, the expiry sweep, payment closing an order it could not fulfil.
Hooking each one would miss the next one added. So this runs at flush: any
Order whose status moves to a closed or finished state in this flush has its
live delivery withdrawn in the same transaction.

* Open offers are closed (closed_reason `order_closed`).
* A delivery the courier has not yet collected is cancelled through the
  state machine.
* A delivery already past pickup cannot be cancelled. That parcel is with a
  rider and the returns flow owns it. It is left alone and logged.
* The assigned courier gets a feed notice. The row is written directly,
  because create_notification_event flushes and this runs inside a flush.
"""

from __future__ import annotations

import logging

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

#: Order statuses after which no courier should be carrying the order.
CLOSED_ORDER_STATUSES = frozenset({"cancelled", "expired", "payment_failed", "refunded", "delivered", "completed"})


def _status_changed_to_closed(order) -> bool:
    history = inspect(order).attrs.status.history
    if not history.added:
        return False
    return str(history.added[-1]) in CLOSED_ORDER_STATUSES


def withdraw_deliveries(session: Session, orders) -> None:
    from datetime import UTC, datetime

    from app.models import Delivery, DeliveryOffer
    from app.models.delivery import TERMINAL_STATUSES
    from app.services.delivery_state_machine import can_apply

    by_id = {order.id: order for order in orders if order.id is not None}
    if not by_id:
        return
    now = datetime.now(UTC)
    with session.no_autoflush:
        for offer in session.scalars(
            select(DeliveryOffer).where(DeliveryOffer.order_id.in_(by_id), DeliveryOffer.status == "open")
        ).all():
            offer.status = "closed"
            offer.closed_reason = "order_closed"
            offer.closed_at = now

        live = session.scalars(
            select(Delivery).where(Delivery.order_id.in_(by_id), Delivery.status.not_in(TERMINAL_STATUSES))
        ).all()
        for delivery in live:
            order = by_id[delivery.order_id]
            if delivery.status in TERMINAL_STATUSES:
                continue  # finished in this same transaction (read back from the session)
            if not can_apply("cancel", delivery.status):
                logger.warning(
                    "Order %s is %s but its delivery %s is %s with a courier; left to the returns flow.",
                    order.order_number, order.status, delivery.id, delivery.status,
                )
                continue
            _call_off(session, delivery, order, order.status)


def _call_off(session: Session, delivery, order, became: str) -> None:
    """Cancel a delivery nobody has collected yet, and tell whoever was on the way."""
    from app.models import NotificationEvent
    from app.models.courier import Courier
    from app.services.delivery_realtime import queue_called_off
    from app.services.delivery_state_machine import apply_transition

    courier = session.get(Courier, delivery.courier_id) if delivery.courier_id else None
    apply_transition(
        session,
        delivery,
        "cancel",
        actor_type="system",
        context={"reason": f"order {became}", "order_number": order.order_number},
    )
    if courier is None:
        return
    title = "Delivery called off"
    body = (
        f"Order {order.order_number} was {became.replace('_', ' ')}. "
        "You don't need to collect it, and you're free to take other work."
    )
    queue_called_off(session, delivery, courier.user_id, title=title, body=body)
    session.add(
        NotificationEvent(
            user_id=courier.user_id,
            kind="delivery_cancelled",
            title=title,
            body=body,
            icon="truck",
            accent="warning",
            route_type="courier_delivery",
            route_target_id=str(delivery.id),
        )
    )


def call_off_package(session: Session, order, package) -> None:
    """One shop's part was cancelled while others go on, so the order itself
    never closes and the flush hook below never sees it."""
    from datetime import UTC, datetime

    from app.models import Delivery, DeliveryOffer
    from app.models.delivery import TERMINAL_STATUSES
    from app.services.delivery_state_machine import can_apply

    if not package.store_id:
        return
    for delivery in session.scalars(
        select(Delivery).where(
            Delivery.order_id == order.id,
            Delivery.vendor_id == package.store_id,
            Delivery.status.not_in(TERMINAL_STATUSES),
        )
    ).all():
        if not can_apply("cancel", delivery.status):
            continue
        for offer in session.scalars(
            select(DeliveryOffer).where(DeliveryOffer.delivery_id == delivery.id, DeliveryOffer.status == "open")
        ).all():
            offer.status, offer.closed_reason = "closed", "order_closed"
            offer.closed_at = datetime.now(UTC)
        from app.services import trip_service

        trip_id = delivery.trip_id
        trip_service.leave_trip(session, delivery)
        _call_off(session, delivery, order, "cancelled")
        session.flush()
        trip_service.reoffer_rest(session, trip_id)


def _before_flush(session: Session, _flush_context, _instances) -> None:
    from app.models import Order

    closing = [
        obj for obj in session.dirty
        if isinstance(obj, Order) and _status_changed_to_closed(obj)
    ]
    if not closing:
        return
    try:
        withdraw_deliveries(session, closing)
    except Exception:  # never let delivery bookkeeping fail an order's own write
        logger.exception("Could not withdraw deliveries for closed orders")


def install() -> None:
    if not event.contains(Session, "before_flush", _before_flush):
        event.listen(Session, "before_flush", _before_flush)
