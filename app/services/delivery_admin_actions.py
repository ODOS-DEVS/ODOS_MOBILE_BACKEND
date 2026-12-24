"""Admin dispatch actions: assign, unassign, cancel, suspend, reinstate.

Every rule that decides whether a rider may hold a delivery lives here, not in
the router, so there is exactly one version of it:

* only an active (not suspended) courier can be given work;
* fleet boundaries hold for admins too -- a vendor's rider carries that
  vendor's deliveries only. An ODOS rider may carry any shop's delivery;
* a rider holds at most `courier_max_active_deliveries` at once;
* nothing is taken off a rider, or cancelled, once the goods are in their hands
  (the state machine's `unassign` and `cancel` windows end at pickup).

Rows are locked FOR UPDATE (delivery, then courier) so an admin assigning while
a rider claims, or two admins assigning at once, serialise instead of both
"winning". None of these functions commit; the caller does, after writing the
audit entry, so the action and its audit land together or not at all.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    ACTIVE_STATUSES,
    Courier,
    Delivery,
    DeliveryOffer,
    DeliveryStatus,
    User,
)
from app.models.courier import COURIER_ACTIVE, COURIER_SUSPENDED
from app.services.delivery_dispatch_service import FLEET_ODOS, FLEET_VENDOR, open_offer
from app.services.delivery_notifications import notify_user
from app.services.delivery_state_machine import TRANSITIONS, apply_transition

S = DeliveryStatus

ASSIGNABLE_STATUSES = TRANSITIONS["assign"][0]
UNASSIGNABLE_STATUSES = TRANSITIONS["unassign"][0]
CANCELLABLE_STATUSES = TRANSITIONS["cancel"][0]


def _closed_order(delivery: Delivery) -> bool:
    from app.services.delivery_order_sync import CLOSED_ORDER_STATUSES

    return delivery.order is None or delivery.order.status in CLOSED_ORDER_STATUSES


def allowed_actions(delivery: Delivery) -> list[str]:
    actions: list[str] = []
    order_open = not _closed_order(delivery)
    if order_open and delivery.status in ASSIGNABLE_STATUSES:
        actions.append("assign")
    if delivery.courier_id is not None and delivery.status in UNASSIGNABLE_STATUSES:
        actions.append("unassign")
    if delivery.status in CANCELLABLE_STATUSES:
        actions.append("cancel")
    from app.services.delivery_codes import DROPOFF_CODE_VISIBLE, PICKUP_CODE_VISIBLE

    if delivery.courier_id is not None and delivery.status in PICKUP_CODE_VISIBLE:
        actions.append("reset_pickup_code")
    if delivery.status in DROPOFF_CODE_VISIBLE:
        actions.append("reset_dropoff_code")
    return actions


def _lock_delivery(db: Session, delivery_id: uuid.UUID) -> Delivery:
    delivery = db.scalar(select(Delivery).where(Delivery.id == delivery_id).with_for_update())
    if delivery is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Delivery not found.")
    return delivery


def _close_open_offers(db: Session, delivery: Delivery, *, reason: str, now: datetime, **fields) -> None:
    for offer in db.scalars(
        select(DeliveryOffer)
        .where(DeliveryOffer.delivery_id == delivery.id, DeliveryOffer.status == "open")
        .with_for_update()
    ).all():
        offer.status = "closed"
        offer.closed_reason = reason
        offer.closed_at = now
        for key, value in fields.items():
            setattr(offer, key, value)


def check_courier_can_take(db: Session, courier: Courier, delivery: Delivery) -> None:
    if courier.status != COURIER_ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This rider is suspended and can't be given deliveries.",
        )
    if courier.vendor_id is not None and courier.vendor_id != delivery.vendor_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This rider rides for another shop and can only carry that shop's deliveries.",
        )
    holding = db.scalar(
        select(func.count(Delivery.id)).where(
            Delivery.courier_id == courier.id,
            Delivery.status.in_(ACTIVE_STATUSES),
            Delivery.id != delivery.id,
        )
    )
    if holding and holding >= max(int(settings.courier_max_active_deliveries or 1), 1):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This rider is already carrying a delivery.",
        )


def assign_delivery(
    db: Session, admin: User, delivery_id: uuid.UUID, courier_id: uuid.UUID, note: str | None
) -> Delivery:
    delivery = _lock_delivery(db, delivery_id)
    if _closed_order(delivery):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This order is closed; it can't be given to a rider.",
        )
    if delivery.status not in ASSIGNABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Only a delivery waiting for a rider can be assigned. "
                "Unassign the current rider first."
            ),
        )
    courier = db.scalar(select(Courier).where(Courier.id == courier_id).with_for_update())
    if courier is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rider not found.")
    check_courier_can_take(db, courier, delivery)

    now = datetime.now(UTC)
    _close_open_offers(
        db,
        delivery,
        reason="admin_assigned",
        now=now,
        claimed_by_courier_id=courier.id,
        assigned_by_admin_user_id=admin.id,
    )
    delivery.courier_id = courier.id
    delivery.fleet = FLEET_VENDOR if courier.vendor_id else FLEET_ODOS
    context: dict[str, str] = {"courier_id": str(courier.id)}
    if note:
        context["note"] = note
    apply_transition(
        db, delivery, "assign", actor_type="admin", actor_user_id=admin.id, context=context
    )
    order = delivery.order
    order.courier_id = courier.id
    order.courier_assigned_at = now
    # A fresh pickup code for the shop to give this rider.
    from app.services.delivery_codes import issue_pickup_code
    from app.services.delivery_realtime import queue_assigned

    issue_pickup_code(delivery)
    queue_assigned(db, delivery, by="admin")
    db.flush()

    notify_user(
        db,
        courier.user,
        kind="courier_delivery_assigned",
        title="New delivery assigned to you",
        body=(
            f"ODOS dispatch gave you order #{order.order_number}"
            + (f" — pick up at {delivery.pickup_name}." if delivery.pickup_name else ".")
        ),
        accent="success",
        action_label="Open delivery",
        route_type="courier_delivery",
        route_target_id=str(delivery.id),
    )
    return delivery


def unassign_delivery(db: Session, admin: User, delivery_id: uuid.UUID, reason: str) -> Delivery:
    delivery = _lock_delivery(db, delivery_id)
    if delivery.courier_id is None or delivery.status not in UNASSIGNABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A rider can only be taken off a delivery before they've picked it up.",
        )
    courier = db.get(Courier, delivery.courier_id)
    apply_transition(
        db,
        delivery,
        "unassign",
        actor_type="admin",
        actor_user_id=admin.id,
        context={"courier_id": str(delivery.courier_id), "reason": reason},
    )
    delivery.courier_id = None
    order = delivery.order
    if order is not None:
        order.courier_id = None
        order.courier_assigned_at = None
    db.flush()
    if not _closed_order(delivery):
        open_offer(db, delivery, actor=admin, actor_type="admin")

    if courier is not None:
        notify_user(
            db,
            courier.user,
            kind="courier_delivery_unassigned",
            title="Delivery taken off you",
            body=(
                f"ODOS dispatch moved order #{order.order_number if order else ''} to another "
                f"rider. Reason: {reason}"
            ),
            accent="warning",
            route_type="courier_delivery",
            route_target_id=str(delivery.id),
        )
    return delivery


def cancel_delivery(db: Session, admin: User, delivery_id: uuid.UUID, reason: str) -> Delivery:
    """Cancel the ODOS delivery (not the order). The shop keeps the order and
    can dispatch it another way."""
    delivery = _lock_delivery(db, delivery_id)
    if delivery.status not in CANCELLABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A delivery can only be cancelled before the rider has picked it up.",
        )
    now = datetime.now(UTC)
    _close_open_offers(db, delivery, reason="cancelled", now=now)
    courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
    apply_transition(
        db,
        delivery,
        "cancel",
        actor_type="admin",
        actor_user_id=admin.id,
        context={"reason": reason},
    )
    delivery.failure_reason = "cancelled_by_admin"
    delivery.failure_note = reason[:500]
    order = delivery.order
    if order is not None and courier is not None and order.courier_id == courier.id:
        order.courier_id = None
        order.courier_assigned_at = None
    db.flush()
    if courier is not None:
        notify_user(
            db,
            courier.user,
            kind="courier_delivery_cancelled",
            title="Delivery cancelled",
            body=(
                f"Order #{order.order_number if order else ''} was cancelled by ODOS dispatch. "
                "You don't need to collect it."
            ),
            accent="warning",
            route_type="courier_delivery",
            route_target_id=str(delivery.id),
        )
    return delivery


def suspend_courier(db: Session, admin: User | None, courier: Courier, reason: str) -> Courier:
    courier.status = COURIER_SUSPENDED
    courier.suspended_reason = reason[:255]
    courier.suspended_at = datetime.now(UTC)
    courier.suspended_by_user_id = admin.id if admin else None
    courier.is_online = False
    db.flush()
    return courier


def reinstate_courier(db: Session, courier: Courier) -> Courier:
    courier.status = COURIER_ACTIVE
    courier.suspended_reason = None
    courier.suspended_at = None
    courier.suspended_by_user_id = None
    db.flush()
    return courier
