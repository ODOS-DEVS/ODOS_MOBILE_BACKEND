"""Courier-facing controller: profile, availability, the pool, claiming, and
the delivery transitions a rider is allowed to trigger.

require_courier_access mirrors require_vendor_access exactly -- same shape,
same reasoning: an admin may act on the app's behalf, a suspended account is
explicitly rejected with a reason rather than falling through to "not found,"
and everyone else needs the approved status.

Three rules hold throughout this file:

1. A rider reads only their own deliveries. Every lookup filters on their
   courier id; nothing takes a delivery id and trusts it.
2. A rider never receives a status to set. They post an intent, and
   delivery_state_machine decides whether it is legal from where the delivery
   actually is.
3. A rider cannot complete anything by asking. `complete_pickup` and
   `complete_delivery` are absent from COURIER_INTENTS; the only way a rider
   reaches them is by typing the code the shop or the shopper holds
   (verify_pickup / verify_dropoff below, delivery_handover_service), which is
   checked server-side before the transition is applied.

And one more since stage 2: nothing this file returns carries a handover code.
The serializers below never read the code columns.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    Courier,
    CourierStatus,
    Delivery,
    DeliveryEvent,
    DeliveryOffer,
    OrderItem,
    Store,
    User,
    UserRole,
    VehicleType,
)
from app.models.courier import COURIER_SUSPENDED
from app.schemas.courier import (
    CourierLocationUpdate,
    CourierProfileCreate,
    CourierProfileRead,
    CourierStatusUpdate,
    DeliveryEventRead,
    DeliveryIntentRequest,
    DeliveryOfferRead,
    DeliveryRead,
    DeliveryTimelineRead,
)
from app.services.delivery_state_machine import (
    COURIER_INTENTS,
    apply_transition,
)

logger = logging.getLogger(__name__)

def require_courier_access(user: User) -> None:
    # Equality, not .value access: UserRole subclasses str, so this works
    # whether SQLAlchemy has round-tripped `role` through the DB's enum type
    # or it is still the raw string a caller just assigned in-session --
    # require_vendor_access uses the same style for the same reason.
    if user.role == UserRole.ADMIN:
        return
    if user.courier_status == CourierStatus.SUSPENDED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Courier access is currently suspended for this account.",
        )
    if user.courier_status != CourierStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account is not an approved courier.",
        )


def _get_courier(db: Session, user: User) -> Courier | None:
    return db.scalar(select(Courier).where(Courier.user_id == user.id))


def _require_courier(db: Session, user: User) -> Courier:
    require_courier_access(user)
    courier = _get_courier(db, user)
    if not courier:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Set up your courier profile first.",
        )
    return courier


def _require_working_courier(db: Session, user: User) -> Courier:
    """A courier allowed to take new work: not suspended.

    A suspended rider can still open the app, see why, and finish the run they
    are physically carrying -- stranding a parcel mid-route helps nobody -- but
    cannot go online, see the pool, or claim. The admin assign path enforces
    the same rule from the other side (delivery_admin_actions).
    """
    courier = _require_courier(db, user)
    if courier.status == COURIER_SUSPENDED:
        reason = f" Reason: {courier.suspended_reason}" if courier.suspended_reason else ""
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Your rider account is suspended.{reason}",
        )
    return courier


def _item_count(db: Session, order_id: uuid.UUID) -> int:
    return int(
        db.scalar(
            select(func.coalesce(func.sum(OrderItem.quantity), 0)).where(
                OrderItem.order_id == order_id
            )
        )
        or 0
    )


# --------------------------------------------------------------------------
# Profile
# --------------------------------------------------------------------------


def fetch_courier_profile(db: Session, user: User) -> CourierProfileRead:
    return CourierProfileRead.model_validate(_require_courier(db, user))


def create_courier_profile(
    db: Session, user: User, payload: CourierProfileCreate
) -> CourierProfileRead:
    require_courier_access(user)

    if _get_courier(db, user):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You already have a courier profile.",
        )

    try:
        vehicle_type = VehicleType(payload.vehicle_type)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown vehicle type. Use one of: {', '.join(v.value for v in VehicleType)}.",
        ) from None

    courier = Courier(
        user_id=user.id,
        vehicle_type=vehicle_type,
        plate_number=payload.plate_number,
    )
    db.add(courier)
    db.commit()
    db.refresh(courier)
    return CourierProfileRead.model_validate(courier)


def update_courier_status(
    db: Session, user: User, payload: CourierStatusUpdate
) -> CourierProfileRead:
    courier = (
        _require_working_courier(db, user) if payload.is_online else _require_courier(db, user)
    )
    courier.is_online = payload.is_online
    db.commit()
    db.refresh(courier)
    return CourierProfileRead.model_validate(courier)


def update_courier_location(
    db: Session, user: User, payload: CourierLocationUpdate
) -> None:
    """Accepted only while the rider is actually carrying something.

    §20 of the delivery brief: do not track riders who are not performing
    delivery work. Enforcing that here rather than trusting the app to stop
    sending is the difference between a policy and a guarantee.
    """
    courier = _require_courier(db, user)

    has_active = db.scalar(
        select(Delivery.id)
        .where(
            Delivery.courier_id == courier.id,
            Delivery.status.in_(ACTIVE_STATUSES),
        )
        .limit(1)
    )
    if not has_active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Location is only shared while you have an active delivery.",
        )

    courier.current_latitude = payload.latitude
    courier.current_longitude = payload.longitude
    courier.location_updated_at = datetime.now(UTC)
    db.commit()


# --------------------------------------------------------------------------
# The pool
# --------------------------------------------------------------------------


def _serialize_offer(db: Session, offer: DeliveryOffer) -> DeliveryOfferRead:
    """Pre-claim view. No street address, no customer, no order value --
    only what a rider needs to decide: where from (name + area), where to
    (area), how far, and what it pays (H1, H2)."""
    delivery = db.get(Delivery, offer.delivery_id) if offer.delivery_id else None
    order = offer.order

    pickup_area = None
    if delivery and delivery.vendor_id:
        store = db.get(Store, delivery.vendor_id)
        if store:
            pickup_area = ", ".join(
                part for part in (store.city, store.region) if part
            ) or None

    return DeliveryOfferRead(
        id=offer.id,
        delivery_id=offer.delivery_id,
        order_number=order.order_number,
        vendor_id=offer.vendor_id,
        pickup_name=delivery.pickup_name if delivery else None,
        pickup_area=pickup_area,
        dropoff_area=(
            delivery.dropoff_area
            if delivery
            else ", ".join(
                part for part in (order.address_city, order.address_region) if part
            )
            or None
        ),
        item_count=_item_count(db, order.id),
        rider_pay_amount=delivery.rider_pay_amount if delivery else None,
        distance_km=delivery.distance_km if delivery else None,
        status=offer.status,
        sla_deadline=offer.sla_deadline,
        created_at=offer.created_at,
    )


def list_delivery_pool(db: Session, user: User) -> list[DeliveryOfferRead]:
    """Open offers this courier may claim.

    A vendor-dedicated courier sees only that vendor's offers. An open-pool
    courier sees only offers that are *not* scoped to a vendor -- the previous
    version let them see every vendor's dedicated work too, which defeated the
    point of a dedicated fleet (H3).
    """
    courier = _require_working_courier(db, user)

    query = (
        select(DeliveryOffer)
        .where(
            DeliveryOffer.status == "open",
            DeliveryOffer.sla_deadline > datetime.now(UTC),
        )
        .order_by(DeliveryOffer.sla_deadline.asc())
    )
    if courier.vendor_id:
        query = query.where(DeliveryOffer.vendor_id == courier.vendor_id)
    else:
        query = query.where(DeliveryOffer.vendor_id.is_(None))
    # Offers on orders that have since closed never show (BIZ-035).
    from app.models import Order
    from app.services.delivery_order_sync import CLOSED_ORDER_STATUSES

    query = query.where(
        DeliveryOffer.order_id.in_(select(Order.id).where(Order.status.not_in(CLOSED_ORDER_STATUSES)))
    )
    # An offer this rider declined stays hidden from them (only them).
    query = query.where(~_declined_by(user).exists())

    return [_serialize_offer(db, offer) for offer in db.scalars(query).all()]


def _declined_by(user: User):
    from sqlalchemy import cast
    from sqlalchemy.types import String

    return select(DeliveryEvent.id).where(
        DeliveryEvent.delivery_id == DeliveryOffer.delivery_id,
        DeliveryEvent.event == "offer_declined",
        DeliveryEvent.actor_user_id == user.id,
        DeliveryEvent.context["offer_id"].astext == cast(DeliveryOffer.id, String),
    )


def claim_delivery_offer(
    db: Session, user: User, offer_id: uuid.UUID
) -> DeliveryRead:
    """The claim mechanic.

    SELECT ... FOR UPDATE SKIP LOCKED, not FOR UPDATE alone: the difference is
    what a second courier sees when they tap the same offer at the same moment.
    FOR UPDATE would make their request *wait* on the first courier's
    transaction and then still fail once it commits, which reads as the app
    hanging. SKIP LOCKED lets the query simply not return a row already locked
    by someone else, so the second courier sees "gone" immediately, correctly,
    without waiting on a stranger's transaction.
    """
    courier = _require_working_courier(db, user)
    if not courier.is_online:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Go online before claiming a delivery.",
        )

    # Lock this courier's row first, so two claims from the same rider
    # serialise. Counted without it, two parallel claims on two offers both saw
    # zero and the rider held two deliveries (BIZ-037, D16).
    db.execute(select(Courier.id).where(Courier.id == courier.id).with_for_update())
    already_holding = db.scalar(
        select(func.count(Delivery.id)).where(
            Delivery.courier_id == courier.id, Delivery.status.in_(ACTIVE_STATUSES)
        )
    )
    if already_holding and already_holding >= max(int(settings.courier_max_active_deliveries or 1), 1):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Finish the delivery you're carrying before claiming another.",
        )

    offer = db.execute(
        select(DeliveryOffer)
        .where(DeliveryOffer.id == offer_id, DeliveryOffer.status == "open")
        .with_for_update(skip_locked=True)
    ).scalar_one_or_none()

    if not offer:
        # Either it never existed, it's not open, or another courier's
        # transaction is holding the row right now -- all three read the same
        # way to the loser: it's gone.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This delivery has already been claimed.",
        )

    if courier.vendor_id and offer.vendor_id != courier.vendor_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This delivery isn't in your pool.",
        )
    if not courier.vendor_id and offer.vendor_id is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This delivery is reserved for that vendor's own riders.",
        )
    if offer.sla_deadline <= datetime.now(UTC):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This offer has expired.",
        )

    delivery = db.get(Delivery, offer.delivery_id) if offer.delivery_id else None
    if delivery is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This delivery is no longer available.",
        )
    # A closed order is never handed to a rider, address and all (BIZ-035).
    from app.services.delivery_order_sync import CLOSED_ORDER_STATUSES

    if delivery.order is None or delivery.order.status in CLOSED_ORDER_STATUSES:
        offer.status = "closed"
        offer.closed_reason = "order_closed"
        offer.closed_at = datetime.now(UTC)
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This delivery is no longer available.",
        )

    now = datetime.now(UTC)
    offer.status = "claimed"
    offer.claimed_by_courier_id = courier.id
    offer.claimed_at = now
    offer.closed_at = now

    delivery.courier_id = courier.id
    delivery.fleet = "vendor" if courier.vendor_id else "odos"
    apply_transition(
        db,
        delivery,
        "claim",
        actor_type="courier",
        actor_user_id=user.id,
        context={"offer_id": str(offer.id)},
    )

    # Denormalized read path the vendor and admin views already query.
    order = delivery.order
    order.courier_id = courier.id
    order.courier_assigned_at = now

    # The shop's code for this rider's pickup; the rider never sees it.
    from app.services.delivery_codes import issue_pickup_code
    from app.services.delivery_realtime import queue_assigned

    issue_pickup_code(delivery)
    queue_assigned(db, delivery, by="claim")
    _tell_vendor_rider_coming(db, delivery, user)

    db.commit()
    db.refresh(delivery)
    return _serialize_delivery(db, delivery)


def _tell_vendor_rider_coming(db: Session, delivery: Delivery, rider: User) -> None:
    store = db.get(Store, delivery.vendor_id) if delivery.vendor_id else None
    order = delivery.order
    if store is None or not store.vendor_user_id or order is None:
        return
    first = (rider.full_name or "").strip().split(" ")[0] or "A rider"
    from app.services.delivery_notifications import notify_user

    notify_user(
        db,
        db.get(User, store.vendor_user_id),
        kind="vendor_order_update",
        title="A rider is on the way",
        body=(
            f"{first} is collecting order #{order.order_number}. Open the order for the pickup "
            "code and give it to the rider when you hand over the package."
        ),
        accent="success",
        action_label="View order",
        route_type="vendor_order",
        route_target_id=str(order.id),
    )


# --------------------------------------------------------------------------
# A rider's own deliveries
# --------------------------------------------------------------------------


#: The rider sees where the customer is, and how to reach them, only once the
#: parcel is in their hands -- and stops seeing it once the run is over.
DROPOFF_REVEALED = frozenset(
    {
        "picked_up",
        "en_route_to_customer",
        "arrived_at_customer",
        "delivery_verification",
        "customer_unavailable",
    }
)


def _size_hint(item_count: int) -> str:
    if item_count <= 2:
        return "small"
    if item_count <= 5:
        return "medium"
    return "large"


def allowed_rider_intents(db: Session, delivery: Delivery) -> list[str]:
    """What the rider may do next, as the screens need it: the plain intents
    that are legal from here, plus the two code checks and the photo
    fallback. Computed from the same rules the endpoints enforce."""
    from app.services import delivery_codes as codes
    from app.services.delivery_state_machine import can_apply

    intents = [i for i in _INTENT_ORDER if can_apply(i, delivery.status)]
    if delivery.status in codes.PICKUP_VERIFIABLE and delivery.pickup_code_locked_at is None:
        intents.append("verify_pickup")
    if delivery.status in codes.DROPOFF_VERIFIABLE:
        attempt = codes.current_attempt(db, delivery)
        if attempt is not None and attempt.code_locked_at is None:
            intents.append("verify_dropoff")
    if delivery.status in codes.DROPOFF_VERIFIABLE:
        intents.append("dropoff_photo")
    return intents


#: Display order for allowed_intents (the forward action first).
_INTENT_ORDER = (
    "start_pickup",
    "arrive_at_pickup",
    "begin_pickup_verification",
    "start_dropoff",
    "arrive_at_customer",
    "begin_delivery_verification",
    "report_customer_unavailable",
    "fail_delivery",
    "start_return",
    "release",
)
assert set(_INTENT_ORDER) == set(COURIER_INTENTS)


def _serialize_delivery(db: Session, delivery: Delivery) -> DeliveryRead:
    """The rider's view of a delivery they hold. Never reads a code column."""
    from app.schemas.courier import (
        CodeAttemptsLeftRead,
        RiderDropoffRead,
        RiderPackageRead,
        RiderPickupRead,
        RiderStepRead,
    )
    from app.services import delivery_codes as codes
    from app.services.delivery_steps import rider_step

    order = delivery.order
    revealed = delivery.status in DROPOFF_REVEALED
    first_name = (order.address_full_name or "").strip().split(" ")[0] or None
    store = db.get(Store, delivery.vendor_id) if delivery.vendor_id else None
    items = _item_count(db, order.id)
    state = codes.code_state(db, delivery)
    return DeliveryRead(
        id=delivery.id,
        order_id=delivery.order_id,
        order_number=order.order_number,
        status=delivery.status,
        vendor_id=delivery.vendor_id,
        pickup_name=delivery.pickup_name,
        pickup_address=delivery.pickup_address,
        pickup_latitude=delivery.pickup_latitude,
        pickup_longitude=delivery.pickup_longitude,
        dropoff_area=delivery.dropoff_area,
        dropoff_address=delivery.dropoff_address if revealed else None,
        dropoff_latitude=delivery.dropoff_latitude if revealed else None,
        dropoff_longitude=delivery.dropoff_longitude if revealed else None,
        # First name only. A rider needs to know who to hand it to, not the
        # customer's full identity.
        customer_name=first_name if revealed else None,
        delivery_instructions=order.delivery_instructions if revealed else None,
        item_count=items,
        attempt_count=delivery.attempt_count,
        failure_reason=delivery.failure_reason,
        rider_pay_amount=delivery.rider_pay_amount,
        distance_km=delivery.distance_km,
        fleet=delivery.fleet,
        offered_at=delivery.offered_at,
        accepted_at=delivery.accepted_at,
        arrived_at_pickup_at=delivery.arrived_at_pickup_at,
        picked_up_at=delivery.picked_up_at,
        arrived_at_customer_at=delivery.arrived_at_customer_at,
        delivered_at=delivery.delivered_at,
        created_at=delivery.created_at,
        pickup=RiderPickupRead(
            name=delivery.pickup_name,
            address=delivery.pickup_address,
            lat=delivery.pickup_latitude,
            lng=delivery.pickup_longitude,
            phone=store.phone if store else None,
        ),
        dropoff=RiderDropoffRead(
            area=delivery.dropoff_area,
            address=delivery.dropoff_address if revealed else None,
            lat=delivery.dropoff_latitude if revealed else None,
            lng=delivery.dropoff_longitude if revealed else None,
            customer_first_name=first_name if revealed else None,
            customer_phone=order.address_phone if revealed else None,
            instructions=order.delivery_instructions if revealed else None,
        ),
        package=RiderPackageRead(item_count=items, size_hint=_size_hint(items)),
        step=RiderStepRead(**rider_step(delivery.status)),
        code_attempts_left=CodeAttemptsLeftRead(
            pickup=state["pickup"]["attempts_left"],
            dropoff=state["dropoff"]["attempts_left"] if state["dropoff"] else None,
        ),
        allowed_intents=allowed_rider_intents(db, delivery),
    )


def _own_delivery(db: Session, courier: Courier, delivery_id: uuid.UUID) -> Delivery:
    """Load a delivery *scoped to this rider*.

    The courier id is part of the query, not checked afterwards, so there is no
    version of this that returns someone else's delivery. A rider asking for an
    id that isn't theirs gets the same 404 as an id that doesn't exist -- it
    tells them nothing about whether it is real.
    """
    delivery = db.scalar(
        select(Delivery).where(
            Delivery.id == delivery_id, Delivery.courier_id == courier.id
        )
    )
    if delivery is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Delivery not found."
        )
    return delivery


def fetch_active_delivery(db: Session, user: User) -> DeliveryRead | None:
    courier = _require_courier(db, user)
    delivery = db.scalar(
        select(Delivery)
        .where(
            Delivery.courier_id == courier.id, Delivery.status.in_(ACTIVE_STATUSES)
        )
        .order_by(Delivery.accepted_at.desc())
        .limit(1)
    )
    return _serialize_delivery(db, delivery) if delivery else None


def fetch_delivery(db: Session, user: User, delivery_id: uuid.UUID) -> DeliveryTimelineRead:
    courier = _require_courier(db, user)
    delivery = _own_delivery(db, courier, delivery_id)
    events = db.scalars(
        select(DeliveryEvent)
        .where(DeliveryEvent.delivery_id == delivery.id)
        .order_by(DeliveryEvent.occurred_at.asc())
    ).all()
    return DeliveryTimelineRead(
        delivery=_serialize_delivery(db, delivery),
        events=[DeliveryEventRead.model_validate(event) for event in events],
    )


def list_delivery_history(
    db: Session, user: User, *, limit: int = 50
) -> list[DeliveryRead]:
    courier = _require_courier(db, user)
    deliveries = db.scalars(
        select(Delivery)
        .where(
            Delivery.courier_id == courier.id,
            Delivery.status.in_(TERMINAL_STATUSES),
        )
        .order_by(Delivery.updated_at.desc())
        .limit(min(limit, 100))
    ).all()
    return [_serialize_delivery(db, delivery) for delivery in deliveries]


def _tell_vendor_rider_released(db: Session, delivery: Delivery) -> None:
    order = delivery.order
    if order is None:
        return
    vendor_ids = {item.vendor_user_id for item in order.items if item.vendor_user_id}
    try:
        from app.controllers.notification_controller import create_notification_event

        for vendor_id in vendor_ids:
            vendor = db.get(User, vendor_id)
            if vendor is None:
                continue
            create_notification_event(
                db,
                vendor,
                kind="vendor_order_update",
                title="Rider handed a delivery back",
                body=f"The rider for order #{order.order_number} handed it back. It is offered to other riders again.",
                icon="bicycle-outline",
                accent="warning",
                action_label="View order",
                route_type="vendor_order",
                route_target_id=str(order.id),
            )
    except Exception:
        logger.exception("Could not tell the vendor about a released delivery on %s", order.order_number)


def advance_delivery(
    db: Session,
    user: User,
    delivery_id: uuid.UUID,
    intent: str,
    payload: DeliveryIntentRequest | None = None,
) -> DeliveryRead:
    """Apply a rider-triggered transition.

    The intent must be one a rider is allowed to trigger at all, and legal from
    the delivery's current state. Both checks are here rather than in the
    route, so no future endpoint can bypass them by calling this differently.
    """
    courier = _require_courier(db, user)
    delivery = _own_delivery(db, courier, delivery_id)

    if intent not in COURIER_INTENTS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="That action isn't available from the rider app.",
        )

    from app.services.delivery_order_sync import CLOSED_ORDER_STATUSES

    if intent == "release" and delivery.order is not None and delivery.order.status in CLOSED_ORDER_STATUSES:
        # A delivery of a finished or cancelled order never goes back to the
        # pool (BIZ-036).
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This order is closed; there is nothing to hand back.",
        )

    payload = payload or DeliveryIntentRequest()
    context: dict[str, str] = {}
    if payload.reason:
        context["reason"] = payload.reason
    if payload.note:
        context["note"] = payload.note

    previous_status = delivery.status
    apply_transition(
        db,
        delivery,
        intent,
        actor_type="courier",
        actor_user_id=user.id,
        context=context or None,
    )

    if intent in {"fail_delivery", "report_customer_unavailable"}:
        delivery.failure_reason = payload.reason
        delivery.failure_note = payload.note
        delivery.attempt_count = (delivery.attempt_count or 0) + 1
        # This attempt's code is dead; a later attempt gets a new one.
        from app.services.delivery_codes import end_dropoff_attempt

        end_dropoff_attempt(db, delivery, outcome="failed", reason=payload.reason or intent)

    if intent == "start_dropoff" and previous_status == "customer_unavailable":
        from app.services.delivery_handover_service import start_new_attempt

        start_new_attempt(db, delivery, rider=user)

    if intent == "release":
        # Handing it back: the delivery returns to the pool and stops being
        # this rider's. The order's denormalized pointer has to let go too, or
        # the vendor view keeps naming a rider who walked away.
        delivery.courier_id = None
        delivery.order.courier_id = None
        delivery.order.courier_assigned_at = None
        # "Goes to the pool again" is what release promised: it used to leave
        # the delivery in pending_assignment with no offer, visible to nobody,
        # and tell nobody (BIZ-038, D16).
        from app.services.delivery_dispatch_service import open_offer

        open_offer(db, delivery, actor_type="system")
        _tell_vendor_rider_released(db, delivery)

    if intent == "arrive_at_pickup":
        delivery.arrived_at_pickup_at = delivery.arrived_at_pickup_at or datetime.now(UTC)

    db.commit()
    db.refresh(delivery)
    return _serialize_delivery(db, delivery)


# --------------------------------------------------------------------------
# Stage 2: verified handovers, the photo fallback, declining an offer, home,
# rider documents
# --------------------------------------------------------------------------


def verify_pickup(db: Session, user: User, delivery_id: uuid.UUID, code: str) -> DeliveryRead:
    from app.services.delivery_handover_service import verify_pickup as _verify

    courier = _require_courier(db, user)
    delivery = _verify(db, user, courier, delivery_id, code)
    return _serialize_delivery(db, delivery)


def verify_dropoff(db: Session, user: User, delivery_id: uuid.UUID, code: str) -> DeliveryRead:
    from app.controllers.wallet_controller import publish_vendor_wallet_updates
    from app.services.delivery_handover_service import verify_dropoff as _verify

    courier = _require_courier(db, user)
    delivery, changed_vendor_ids = _verify(db, user, courier, delivery_id, code)
    for vendor_user_id in changed_vendor_ids:
        publish_vendor_wallet_updates(vendor_user_id)
    return _serialize_delivery(db, delivery)


async def record_dropoff_photo(
    db: Session, user: User, delivery_id: uuid.UUID, photo, note: str | None
) -> DeliveryRead:
    from app.services.delivery_handover_service import record_dropoff_photo as _record
    from app.services.media_service import save_private_document_upload

    courier = _require_courier(db, user)
    _own_delivery(db, courier, delivery_id)  # 404 before storing anything
    content_type = (getattr(photo, "content_type", "") or "").split(";")[0].strip().lower()
    if not content_type.startswith("image/"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The drop-off proof must be a photo (JPG, PNG or WEBP).",
        )
    key = await save_private_document_upload(photo, f"deliveries/proof/{delivery_id}")
    delivery = _record(db, user, courier, delivery_id, key, note)
    return _serialize_delivery(db, delivery)


def decline_offer(db: Session, user: User, offer_id: uuid.UUID, reason: str | None) -> dict:
    """Hide an open offer from this rider. Everyone else still sees it."""
    courier = _require_courier(db, user)
    offer = db.get(DeliveryOffer, offer_id)
    if offer is None or offer.delivery_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Offer not found.")
    in_scope = (offer.vendor_id == courier.vendor_id) if courier.vendor_id else offer.vendor_id is None
    if not in_scope:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Offer not found.")
    already = db.scalar(
        select(DeliveryEvent.id).where(
            DeliveryEvent.delivery_id == offer.delivery_id,
            DeliveryEvent.event == "offer_declined",
            DeliveryEvent.actor_user_id == user.id,
            DeliveryEvent.context["offer_id"].astext == str(offer.id),
        )
    )
    if already is None:
        delivery = db.get(Delivery, offer.delivery_id)
        context = {"offer_id": str(offer.id), "courier_id": str(courier.id)}
        if reason:
            context["reason"] = reason
        db.add(
            DeliveryEvent(
                delivery_id=offer.delivery_id,
                event="offer_declined",
                from_status=delivery.status if delivery else None,
                to_status=delivery.status if delivery else None,
                actor_type="courier",
                actor_user_id=user.id,
                context=context,
            )
        )
        db.commit()
    return {"offer_id": offer.id, "declined": True}


def _open_offer_count(db: Session, user: User, courier: Courier) -> int:
    if courier.status == COURIER_SUSPENDED:
        return 0
    return len(list_delivery_pool(db, user))


def fetch_home(db: Session, user: User):
    from datetime import timedelta

    from app.models import CourierApplication
    from app.schemas.courier import CourierHomeRead, HomeNotice, HomeToday
    from app.services.courier_wallet_service import earnings_between, today_bounds

    courier = _require_courier(db, user)
    start, end = today_bounds()
    total, _bonus, deliveries, _series = earnings_between(db, courier, start, end)
    active = db.scalar(
        select(Delivery.id)
        .where(Delivery.courier_id == courier.id, Delivery.status.in_(ACTIVE_STATUSES))
        .order_by(Delivery.accepted_at.desc())
        .limit(1)
    )

    notices: list[HomeNotice] = []
    if courier.status == COURIER_SUSPENDED:
        notices.append(
            HomeNotice(
                kind="suspended",
                text=(
                    "Your rider account is suspended"
                    + (f": {courier.suspended_reason}" if courier.suspended_reason else ".")
                ),
                action="contact_support",
            )
        )
    application = db.scalar(select(CourierApplication).where(CourierApplication.user_id == user.id))
    expires = application.licence_expires_at if application else None
    if expires is not None:
        today = datetime.now(UTC).date()
        if expires < today:
            notices.append(
                HomeNotice(
                    kind="licence_expired",
                    text=f"Your licence expired on {expires:%d %b %Y}. Upload your new licence.",
                    action="update_documents",
                )
            )
        elif expires <= today + timedelta(days=30):
            days = (expires - today).days
            notices.append(
                HomeNotice(
                    kind="licence_expiring",
                    text=(
                        f"Your licence expires in {days} day{'s' if days != 1 else ''} "
                        f"({expires:%d %b %Y}). Upload your new licence."
                    ),
                    action="update_documents",
                )
            )
    if not courier.is_online and courier.status != COURIER_SUSPENDED and active is None:
        notices.append(
            HomeNotice(kind="offline", text="You're offline. Go online to get delivery offers.", action="go_online")
        )

    return CourierHomeRead(
        is_online=courier.is_online,
        today=HomeToday(earnings=total, deliveries=deliveries, online_minutes=None),
        rating=courier.rating,
        active_delivery_id=active,
        open_offers_count=_open_offer_count(db, user, courier),
        notices=notices,
    )


async def upload_application_document(db: Session, user: User, kind: str, upload) -> dict:
    """Store a rider's identity/licence/vehicle document privately and return
    its key. The key goes into POST /courier/application; only an admin with
    delivery.manage_personnel can read the document back."""
    from app.schemas.courier import DOCUMENT_KINDS
    from app.services.media_service import save_private_document_upload

    if kind not in DOCUMENT_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Unknown document kind. Use one of: {', '.join(DOCUMENT_KINDS)}.",
        )
    key = await save_private_document_upload(upload, f"couriers/documents/{user.id}")
    # Deliberately not logged with the key.
    logger.info("Rider document (%s) stored for user %s", kind, user.id)
    return {"key": key, "kind": kind}
