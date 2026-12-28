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
from sqlalchemy import func, literal, or_, select, tuple_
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
    DeliveryStatus,
    Order,
    OrderItem,
    Store,
    User,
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
    # An administrator is no exception: riding means holding customers' addresses
    # and phone numbers, so staff who ride apply like anyone else.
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
    if not payload.is_online and not _holds_delivery(db, courier):
        # Off duty: where they are is nobody's business.
        forget_position(courier)
    db.commit()
    db.refresh(courier)
    return CourierProfileRead.model_validate(courier)


def _holds_delivery(db: Session, courier: Courier) -> bool:
    return bool(
        db.scalar(
            select(Delivery.id)
            .where(Delivery.courier_id == courier.id, Delivery.status.in_(ACTIVE_STATUSES))
            .limit(1)
        )
    )


def forget_position(courier: Courier) -> None:
    courier.current_latitude = courier.current_longitude = None
    courier.current_heading = courier.current_speed = courier.location_accuracy = None
    courier.location_updated_at = None


def update_courier_location(
    db: Session, user: User, payload: CourierLocationUpdate
) -> None:
    """Accepted only from a rider at work: carrying something, or online and
    waiting for it, when it decides who is nearest to a shop and is shown to no
    shop or shopper (delivery_tracking_service hides it until they accept).

    §20 of the delivery brief: do not track riders who are not performing
    delivery work. Enforcing that here rather than trusting the app to stop
    sending is the difference between a policy and a guarantee.
    """
    courier = _require_courier(db, user)
    waiting = courier.is_online and courier.status != COURIER_SUSPENDED
    if not waiting and not _holds_delivery(db, courier):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Location is only shared while you're online or on a delivery.",
        )

    from app.services.delivery_tracking_service import record_location

    record_location(db, courier, payload)


def fetch_delivery_route(
    db: Session, user: User, delivery_id: uuid.UUID, latitude: float, longitude: float
) -> dict:
    from app.services.delivery_tracking_service import rider_route

    courier = _require_courier(db, user)
    return rider_route(db, courier, _own_delivery(db, courier, delivery_id), (latitude, longitude))


def list_busy_areas(db: Session, user: User) -> list[dict]:
    from app.services.delivery_tracking_service import busy_areas

    return busy_areas(db, _require_courier(db, user))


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
        pickup_latitude=delivery.pickup_latitude if delivery else None,
        pickup_longitude=delivery.pickup_longitude if delivery else None,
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
        paid_km=(
            settings.rider_pay_max_km
            if delivery and (delivery.rider_pay_breakdown or {}).get("distance_capped")
            else None
        ),
        asked_for_you=offer.requested_by == "shop" and len(offer.invited_courier_ids or []) == 1,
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
        query = query.where(
            DeliveryOffer.vendor_id.is_(None),
            # Not their turn yet: riders nearer the shop are asked first.
            or_(
                DeliveryOffer.invited_courier_ids.is_(None),
                DeliveryOffer.invited_courier_ids.contains([str(courier.id)]),
            ),
        )
    # Offers on orders that have since closed never show (BIZ-035).
    from app.models import Order
    from app.services.delivery_order_sync import CLOSED_ORDER_STATUSES

    query = query.where(
        DeliveryOffer.order_id.in_(select(Order.id).where(Order.status.not_in(CLOSED_ORDER_STATUSES)))
    )
    # An offer this rider declined stays hidden from them (only them).
    query = query.where(~_declined_by(user).exists())

    offers = db.scalars(query).all()
    if not courier.vendor_id:
        offers = [o for o in offers if not _has_own_interest(db, user, o.delivery_id)]
    return [_serialize_offer(db, offer) for offer in offers]


def _has_own_interest(db: Session, user: User, delivery_id) -> bool:
    from app.services.rider_matching import own_interest

    delivery = db.get(Delivery, delivery_id) if delivery_id else None
    return delivery is not None and user.id in own_interest(db, delivery)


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
    hanging. (The order lock before it can wait, but only as long as one short
    transaction: nothing slow happens while it is held.) SKIP LOCKED lets the query simply not return a row already locked
    by someone else, so the second courier sees "gone" immediately, correctly,
    without waiting on a stranger's transaction.
    """
    courier = _require_working_courier(db, user)
    if not courier.is_online:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Go online before claiming a delivery.",
        )

    # The order before anything else, as cancelling, dispatching and assigning
    # do, so none of them can deadlock with a claim.
    from app.services.delivery_lifecycle_service import _lock_order_by_id

    order_id = db.scalar(select(DeliveryOffer.order_id).where(DeliveryOffer.id == offer_id))
    if order_id is not None:
        _lock_order_by_id(db, order_id)

    # Then this courier's row, so two claims from the same rider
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
    if offer.invited_courier_ids is not None and str(courier.id) not in offer.invited_courier_ids:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This delivery isn't in your pool.",
        )
    if db.scalar(select(_declined_by(user).where(DeliveryOffer.id == offer.id).exists())):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You turned this delivery down, so it has gone to other riders.",
        )
    if not courier.vendor_id and _has_own_interest(db, user, offer.delivery_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can't deliver your own order, or one from your own shop.",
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

    from app.services.delivery_dispatch_service import refuse_while_cancellation_is_open

    refuse_while_cancellation_is_open(delivery.order)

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
    from app.services.delivery_notifications import tell_rider_found

    tell_rider_found(db, delivery)

    db.commit()
    db.refresh(delivery)
    return _serialize_delivery(db, delivery)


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


def _came_by(db: Session, delivery: Delivery) -> str | None:
    """How this rider got it, from the last time it was given to anyone."""
    given = db.scalar(
        select(DeliveryEvent)
        .where(DeliveryEvent.delivery_id == delivery.id, DeliveryEvent.event.in_(("claim", "assign")))
        .order_by(DeliveryEvent.occurred_at.desc())
        .limit(1)
    )
    if given is None:
        return None
    if given.event == "assign":
        return "shop" if given.actor_type == "vendor" else "odos"
    offer_id = (given.context or {}).get("offer_id")
    offer = db.get(DeliveryOffer, uuid.UUID(offer_id)) if offer_id else None
    # A shop's request that the rider let pass goes on to others, on the same
    # offer. For them it was an ordinary one.
    asked = (
        offer is not None
        and offer.requested_by == "shop"
        and offer.invited_courier_ids == [str(delivery.courier_id)]
    )
    return "asked" if asked else "offer"


#: When a delivery ended. A lost package has no time of its own, so its last change.
_finished_column = func.coalesce(
    Delivery.delivered_at, Delivery.returned_at, Delivery.cancelled_at, Delivery.updated_at
)


def _finished_at(delivery: Delivery) -> datetime | None:
    if delivery.status not in TERMINAL_STATUSES:
        return None
    return delivery.delivered_at or delivery.returned_at or delivery.cancelled_at or delivery.updated_at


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
    from app.services.delivery_settlement_service import failed_trip_needs_review, failed_trip_pay
    from app.services.delivery_steps import rider_step

    order = delivery.order
    revealed = delivery.status in DROPOFF_REVEALED
    first_name = (order.address_full_name or "").strip().split(" ")[0] or None
    store = db.get(Store, delivery.vendor_id) if delivery.vendor_id else None
    items = _item_count(db, order.id)
    trip_pay = failed_trip_pay(db, delivery)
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
        failed_trip_pay=None if delivery.failed_trip_review == "refused" else trip_pay,
        failed_trip_pay_checked=(
            trip_pay is not None and delivery.failed_trip_review != "paid" and failed_trip_needs_review(db, delivery)
        ),
        rider_pay_amount=delivery.rider_pay_amount,
        distance_km=delivery.distance_km,
        fleet=delivery.fleet,
        came_by=_came_by(db, delivery),
        finished_at=_finished_at(delivery),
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
    db: Session,
    user: User,
    *,
    limit: int = 50,
    after: uuid.UUID | None = None,
    outcome: str | None = None,
    since: datetime | None = None,
    search: str | None = None,
) -> list[DeliveryRead]:
    """Everything this rider has finished, newest first. `after` is the last
    delivery already on the screen, so the list goes back as far as they do."""
    courier = _require_courier(db, user)
    stmt = select(Delivery).where(
        Delivery.courier_id == courier.id, Delivery.status.in_(TERMINAL_STATUSES)
    )
    if outcome == "delivered":
        stmt = stmt.where(Delivery.status == DeliveryStatus.DELIVERED.value)
    elif outcome == "not_delivered":
        stmt = stmt.where(Delivery.status != DeliveryStatus.DELIVERED.value)
    if since is not None:
        stmt = stmt.where(_finished_column >= since)
    words = (search or "").split()[:6]
    if words:
        stmt = stmt.join(Order, Order.id == Delivery.order_id)
        for word in words:
            stmt = stmt.where(
                or_(
                    Delivery.pickup_name.icontains(word, autoescape=True),
                    Delivery.dropoff_area.icontains(word, autoescape=True),
                    Order.order_number.icontains(word.lstrip("#"), autoescape=True),
                )
            )
    if after is not None:
        last = _own_delivery(db, courier, after)
        stmt = stmt.where(
            tuple_(_finished_column, Delivery.id) < tuple_(literal(_finished_at(last)), literal(last.id))
        )
    deliveries = db.scalars(
        stmt.order_by(_finished_column.desc(), Delivery.id.desc()).limit(max(1, min(limit, 100)))
    ).all()
    return [_serialize_delivery(db, delivery) for delivery in deliveries]


def _tell_vendor_rider_released(
    db: Session, delivery: Delivery, reason: str | None = None, note: str | None = None
) -> None:
    order = delivery.order
    if order is None:
        return
    if reason == "package_damaged":
        title = "Package needs repacking"
        body = f"The rider found the package for order #{order.order_number} damaged and left it with you."
        if note and note.strip():
            body += f" They wrote: \"{note.strip()}\"."
        body += " Repack it for the next rider."
    else:
        title = "Rider handed a delivery back"
        body = f"The rider for order #{order.order_number} handed it back. It is offered to other riders again."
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
                title=title,
                body=body,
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
    # Locked: a shop confirming a return, or a second tap, at the same moment
    # must not be overwritten by a move decided from the old status.
    from app.services.delivery_handover_service import _lock_held_delivery

    _, delivery = _lock_held_delivery(db, courier, delivery_id)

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
    if intent == "start_dropoff" and previous_status == "customer_unavailable":
        from app.services.delivery_handover_service import refuse_another_attempt

        refuse_another_attempt(db, delivery)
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

    from app.services import delivery_notifications as tell

    if intent == "fail_delivery":
        # The package is in the rider's hands, so failing it means taking it
        # back. Without this the delivery stopped here for good.
        from app.services.delivery_return_service import send_back

        send_back(db, delivery)
        tell.tell_shopper_failed(db, delivery)
    elif intent == "report_customer_unavailable":
        tell.tell_shopper_missed(db, delivery)
    elif intent == "arrive_at_pickup":
        tell.tell_vendor_rider_arrived(db, delivery)
    elif intent == "arrive_at_customer":
        from app.services.delivery_settlement_service import note_arrival

        note_arrival(delivery, courier)
        tell.tell_shopper_arrived(db, delivery)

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
        from app.services.delivery_dispatch_service import open_offer, widen_if_all_said_no

        offer = open_offer(db, delivery, actor_type="system")
        # To other riders: the one who just gave it up isn't asked again.
        _record_decline(db, user, courier, offer, "handed_back")
        db.flush()
        widen_if_all_said_no(db, offer)
        _tell_vendor_rider_released(db, delivery, payload.reason, payload.note)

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


def _record_decline(db: Session, user: User, courier: Courier, offer: DeliveryOffer, reason: str | None) -> None:
    """Hide this offer from this rider: the pool and the alerts both read it."""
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
        _record_decline(db, user, courier, offer, reason)
        db.flush()
        from app.services.delivery_dispatch_service import widen_if_all_said_no

        widen_if_all_said_no(db, offer)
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
                    "The shop you rode for removed you. Contact ODOS support to ride for ODOS."
                    if courier.suspended_reason == "Removed by vendor"
                    else "Your rider account is suspended"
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
    from app.core.rate_limit import limit_document_upload

    limit_document_upload(user)
    key = await save_private_document_upload(upload, f"couriers/documents/{user.id}")
    # Deliberately not logged with the key.
    logger.info("Rider document (%s) stored for user %s", kind, user.id)
    return {"key": key, "kind": kind}
