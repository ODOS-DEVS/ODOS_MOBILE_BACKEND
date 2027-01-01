"""Delivery events over the existing per-user WebSocket fanout (/api/ws), and
the rider push that goes with a new offer.

Events are queued on the session while work happens and published only after
the transaction commits, so a client is never told about a claim, a status or
an offer that then rolled back. Resolution (who hears it, what they hear) runs
just before commit, inside the transaction, so it reads the same rows the
change wrote. A failure here is logged and swallowed: realtime is a
convenience on top of polling, never a reason to fail the action.

Payload rules (tested in tests/test_delivery_stage2.py):
* never a handover code -- not to the rider, not even to the code's holder
  (they read it from their own order page);
* no street address, no customer name or phone, no basket value: the
  `delivery.offered` frame is exactly the pool's redacted offer.

Event names live in app/core/event_types.py.
"""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from types import SimpleNamespace

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session, object_session

from app.core.event_types import (
    ACCOUNT_UPDATED,
    DELIVERY_ASSIGNED,
    DELIVERY_CODE_LOCKED,
    DELIVERY_OFFER_CLOSED,
    DELIVERY_OFFERED,
    DELIVERY_STATUS_CHANGED,
)

logger = logging.getLogger(__name__)

_OUTBOX = "delivery_realtime_outbox"
_READY = "delivery_realtime_ready"


def _outbox(db: Session) -> list:
    return db.info.setdefault(_OUTBOX, [])


# --------------------------------------------------------------------------
# Queueing (called from the code that makes the change)
# --------------------------------------------------------------------------


def send_after_commit(db: Session, user_id, event_type: str, payload: dict) -> None:
    """A phone that hears of a change asks for it at once, so it must not hear
    before the change is saved. Dropped if the transaction is rolled back."""
    db.info.setdefault(_READY, ([], []))[0].append(([str(user_id)], event_type, payload))


def tell_account_changed(db: Session, user_id) -> None:
    """What this person may do has changed (their shop was approved, turned down,
    suspended or restored), so their open app and site look again at once."""
    if user_id:
        send_after_commit(db, user_id, ACCOUNT_UPDATED, {"user_id": str(user_id)})


def queue_status_changed(db: Session, delivery, previous: str | None, current: str) -> None:
    try:
        _outbox(db).append(("status_changed", delivery.id, previous, current))
    except Exception:  # pragma: no cover - defensive
        logger.exception("Could not queue delivery status event")


def queue_offered(db: Session, offer, *, again: bool = False, already_rung: list[str] | None = None) -> None:
    """`again` is another round of an offer riders have already been pushed: open
    apps show it, but phones don't ring every minute. When the round also reaches
    new riders, `already_rung` lists the couriers who had it, and only the new
    ones ring."""
    _outbox(db).append(("offered", offer.id, again, already_rung))


def queue_offer_closed(db: Session, offer_id) -> None:
    _outbox(db).append(("offer_closed", offer_id))


def queue_assigned(db: Session, delivery, *, by: str) -> None:
    _outbox(db).append(("assigned", delivery.id, by))


def queue_push(db: Session, user, *, title: str, body: str, data: dict) -> None:
    """Sent once this transaction commits, so a slow Expo never holds its locks
    and nobody hears about something that was rolled back."""
    for_rider = str(data.get("routeType") or "").startswith("courier_")
    token = user.rider_phone if for_rider else user.expo_push_token
    if not token:
        return
    _outbox(db).append(
        ("push", {"user_id": user.id, "token": token, "title": title, "body": body, "data": data})
    )


def queue_called_off(db: Session, delivery, user_id, *, title: str, body: str) -> None:
    """The order closed while a rider was on the way: their phone has to ring, not just the inbox."""
    _outbox(db).append(("called_off", delivery.id, user_id, title, body))


def queue_code_locked(db: Session, delivery, which: str) -> None:
    _outbox(db).append(("code_locked", delivery.id, which))


# --------------------------------------------------------------------------
# Payload builders -- pure functions of rows, tested for leaks
# --------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def status_changed_payload(delivery, previous: str | None) -> dict:
    from app.services.delivery_steps import public_step_label, rider_step

    return {
        "delivery_id": str(delivery.id),
        "order_id": str(delivery.order_id),
        "status": delivery.status,
        "previous_status": previous,
        "step": rider_step(delivery.status),
        "step_label": public_step_label(delivery.status),
        "fleet": delivery.fleet,
        "occurred_at": datetime.now(UTC).isoformat(),
    }


def offered_payload(db: Session, offer) -> dict:
    """The pool's own redacted serializer, so the frame can never say more
    than GET /courier/pool does."""
    from app.controllers.courier_controller import _serialize_offer

    return _serialize_offer(db, offer).model_dump(mode="json")


def _refused_by(db: Session, offer) -> set:
    """Riders this offer is hidden from, such as the one who just handed the delivery back."""
    from app.models import DeliveryEvent

    return set(
        db.scalars(
            select(DeliveryEvent.actor_user_id).where(
                DeliveryEvent.delivery_id == offer.delivery_id,
                DeliveryEvent.event == "offer_declined",
                DeliveryEvent.context["offer_id"].astext == str(offer.id),
            )
        )
    )


def offer_closed_payload(offer) -> dict:
    reason = offer.closed_reason or ("claimed" if offer.status == "claimed" else offer.status)
    return {
        "offer_id": str(offer.id),
        "delivery_id": str(offer.delivery_id) if offer.delivery_id else None,
        "reason": reason,
    }


def assigned_payload(delivery, *, by: str) -> dict:
    return {
        "delivery_id": str(delivery.id),
        "order_id": str(delivery.order_id),
        "status": delivery.status,
        "pickup_name": delivery.pickup_name,
        "dropoff_area": delivery.dropoff_area,
        "rider_pay_amount": delivery.rider_pay_amount,
        "distance_km": delivery.distance_km,
        "assigned_by": by,
    }


def code_locked_payload(delivery, which: str) -> dict:
    return {
        "delivery_id": str(delivery.id),
        "order_id": str(delivery.order_id),
        "which": which,
        "status": delivery.status,
    }


# --------------------------------------------------------------------------
# Audiences
# --------------------------------------------------------------------------


def _staff_ids(db: Session, cache: dict) -> list[str]:
    if "staff" not in cache:
        from app.services.delivery_ops_monitor_service import _admin_users

        cache["staff"] = [str(u.id) for u in _admin_users(db)]
    return cache["staff"]


def delivery_audience(db: Session, delivery, cache: dict) -> list[str]:
    """Rider holding it, the shop's owner, the shopper, and staff who can see
    deliveries."""
    from app.models import Courier, Order, Store

    ids: list[str] = []
    if delivery.courier_id:
        courier = db.get(Courier, delivery.courier_id)
        if courier is not None:
            ids.append(str(courier.user_id))
    if delivery.vendor_id:
        store = db.get(Store, delivery.vendor_id)
        if store is not None and store.vendor_user_id:
            ids.append(str(store.vendor_user_id))
    order = db.get(Order, delivery.order_id)
    if order is not None and order.user_id:
        ids.append(str(order.user_id))
    ids.extend(_staff_ids(db, cache))
    return list(dict.fromkeys(ids))


def eligible_riders(db: Session, vendor_scope: str | None, invited: list[str] | None = None):
    """Online, active riders who would see an offer with this scope in their
    pool: the shop's own riders for a vendor-scoped offer, ODOS riders for a
    pool offer, and of those only the ones `invited` so far."""
    from app.models import Courier, User
    from app.models.courier import COURIER_ACTIVE

    stmt = (
        select(
            Courier.id, Courier.user_id, User.allow_notifications,
            func.coalesce(User.rider_push_token, User.expo_push_token).label("phone"),
        )
        .join(User, User.id == Courier.user_id)
        .where(Courier.is_online.is_(True), Courier.status == COURIER_ACTIVE, User.is_active.is_(True))
    )
    if invited is not None:
        stmt = stmt.where(Courier.id.in_(invited))
    stmt = (
        stmt.where(Courier.vendor_id == vendor_scope)
        if vendor_scope
        else stmt.where(Courier.vendor_id.is_(None))
    )
    return db.execute(stmt).all()


# --------------------------------------------------------------------------
# Resolution (before commit) and publishing (after commit)
# --------------------------------------------------------------------------


def resolve(db: Session, items: list) -> tuple[list[tuple[list[str], str, dict]], list[dict]]:
    """Turn queued intents into (recipients, type, payload) messages and push
    jobs. Exposed for tests; normally run by the before_commit hook."""
    from app.models import Delivery, DeliveryOffer

    messages: list[tuple[list[str], str, dict]] = []
    pushes: list[dict] = []
    cache: dict = {}
    for item in items:
        kind = item[0]
        try:
            if kind == "status_changed":
                _, delivery_id, previous, _current = item
                delivery = db.get(Delivery, delivery_id)
                if delivery is None:
                    continue
                messages.append(
                    (
                        delivery_audience(db, delivery, cache),
                        DELIVERY_STATUS_CHANGED,
                        status_changed_payload(delivery, previous),
                    )
                )
            elif kind == "offered":
                offer = db.get(DeliveryOffer, item[1])
                if offer is None or offer.status != "open":
                    continue
                refused = _refused_by(db, offer)
                if offer.vendor_id is None and (delivery := db.get(Delivery, offer.delivery_id)):
                    from app.services.rider_matching import own_interest

                    refused |= own_interest(db, delivery)
                riders = [
                    r
                    for r in eligible_riders(db, offer.vendor_id, offer.invited_courier_ids)
                    if r.user_id not in refused
                ]
                if not riders:
                    continue
                payload = offered_payload(db, offer)
                messages.append(([str(r.user_id) for r in riders], DELIVERY_OFFERED, payload))
                again, already_rung = (*item[2:], None, None)[:2]
                if again and already_rung is None:
                    continue
                ringing = [r for r in riders if str(r.id) not in (already_rung or ())]
                pay = payload.get("rider_pay_amount")
                body = " → ".join(
                    part for part in (payload.get("pickup_name"), payload.get("dropoff_area")) if part
                ) or "A delivery is waiting"
                if pay is not None:
                    body = f"{body} · GH₵{float(pay):.2f}"
                for rider in ringing:
                    if rider.phone and rider.allow_notifications:
                        pushes.append(
                            {
                                "user_id": rider.user_id,
                                "token": rider.phone,
                                "title": "New delivery nearby",
                                "body": body,
                                "data": {
                                    "type": "courier_offer",
                                    "routeType": "courier_offer",
                                    "routeTargetId": str(offer.id),
                                },
                                "rings": True,
                            }
                        )
            elif kind == "offer_closed":
                offer = db.get(DeliveryOffer, item[1])
                if offer is None:
                    continue
                riders = eligible_riders(db, offer.vendor_id, offer.invited_courier_ids)
                if riders:
                    messages.append(
                        (
                            [str(r.user_id) for r in riders],
                            DELIVERY_OFFER_CLOSED,
                            offer_closed_payload(offer),
                        )
                    )
            elif kind == "assigned":
                delivery = db.get(Delivery, item[1])
                if delivery is None or delivery.courier_id is None:
                    continue
                from app.models import Courier

                courier = db.get(Courier, delivery.courier_id)
                if courier is not None:
                    messages.append(
                        (
                            [str(courier.user_id)],
                            DELIVERY_ASSIGNED,
                            assigned_payload(delivery, by=item[2]),
                        )
                    )
            elif kind == "push":
                pushes.append(item[1])
            elif kind == "called_off":
                from app.models import User

                _, delivery_id, user_id, title, body = item
                rider = db.get(User, user_id)
                if rider is not None and rider.rider_phone and rider.allow_notifications:
                    pushes.append(
                        {
                            "user_id": rider.id,
                            "token": rider.rider_phone,
                            "title": title,
                            "body": body,
                            "data": {
                                "type": "delivery_cancelled",
                                "routeType": "courier_delivery",
                                "routeTargetId": str(delivery_id),
                            },
                        }
                    )
            elif kind == "code_locked":
                delivery = db.get(Delivery, item[1])
                if delivery is None:
                    continue
                messages.append(
                    (
                        _staff_ids(db, cache),
                        DELIVERY_CODE_LOCKED,
                        code_locked_payload(delivery, item[2]),
                    )
                )
        except Exception:
            logger.exception("Could not resolve delivery realtime event %s", kind)
    return messages, pushes


def _send_pushes(jobs: list[dict]) -> None:
    from app.services.push_service import (
        RIDER_REQUEST_CHANNEL,
        RIDER_REQUEST_SOUND,
        send_expo_push_notification,
    )

    for job in jobs:
        ring = {"channel_id": RIDER_REQUEST_CHANNEL, "sound": RIDER_REQUEST_SOUND} if job.get("rings") else {}
        try:
            send_expo_push_notification(
                user=SimpleNamespace(
                    id=job["user_id"], expo_push_token=job["token"], allow_notifications=True
                ),
                title=job["title"],
                body=job["body"],
                data=job["data"],
                **ring,
            )
        except Exception:
            logger.exception("Delivery push failed for user %s", job.get("user_id"))


def _before_commit(session: Session) -> None:
    if not session.info.get(_OUTBOX) and not any(
        _touches_deliveries(obj) for obj in (*session.new, *session.dirty)
    ):
        return
    # Flush first: the flush commit() is about to do can itself move a
    # delivery (delivery_order_sync runs at flush), and those events must make
    # this commit rather than wait for the next one.
    session.flush()
    items = session.info.pop(_OUTBOX, None)
    if not items:
        return
    try:
        ready = resolve(session, items)
    except Exception:
        logger.exception("Could not resolve delivery realtime events")
        return
    pending = session.info.setdefault(_READY, ([], []))
    pending[0].extend(ready[0])
    pending[1].extend(ready[1])


def _touches_deliveries(obj) -> bool:
    from app.models import Delivery, DeliveryOffer, Order

    return isinstance(obj, (Delivery, DeliveryOffer, Order))


def _after_commit(session: Session) -> None:
    ready = session.info.pop(_READY, None)
    if not ready:
        return
    messages, pushes = ready
    from app.services.realtime_service import realtime_manager

    for user_ids, event_type, payload in messages:
        if not user_ids:
            continue
        try:
            realtime_manager.publish_many_user_event_sync(user_ids, event_type, payload)
        except Exception:
            logger.exception("Could not publish %s", event_type)
    if pushes:
        # Off the request thread: one slow Expo call must not hold a claim.
        threading.Thread(target=_send_pushes, args=(pushes,), daemon=True).start()


def _after_rollback(session: Session) -> None:
    session.info.pop(_OUTBOX, None)
    session.info.pop(_READY, None)


def _offer_status_set(target, value, oldvalue, _initiator) -> None:
    """Every path that closes an offer (claim, assign, expiry, widening,
    supersede, cancel, order closing) sets status away from 'open'; hooking
    the attribute covers the ones added later too."""
    if oldvalue != "open" or value == "open":
        return
    session = object_session(target)
    if session is None or target.id is None:
        return
    queue_offer_closed(session, target.id)


def install() -> None:
    from app.models import DeliveryOffer

    if not event.contains(Session, "before_commit", _before_commit):
        event.listen(Session, "before_commit", _before_commit)
        event.listen(Session, "after_commit", _after_commit)
        event.listen(Session, "after_rollback", _after_rollback)
    if not event.contains(DeliveryOffer.status, "set", _offer_status_set):
        event.listen(DeliveryOffer.status, "set", _offer_status_set)

