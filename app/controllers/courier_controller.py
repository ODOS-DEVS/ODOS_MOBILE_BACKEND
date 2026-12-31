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
    OfferStopRead,
    TripPartRead,
    TripRead,
    TripStopRead,
)
from app.services import trip_service as trips
from app.services.delivery_state_machine import (
    COURIER_INTENTS,
    apply_transition,
    can_apply,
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


def _item_count(db: Session, order_id: uuid.UUID, store_id: str | None = None) -> int:
    query = select(func.coalesce(func.sum(OrderItem.quantity), 0)).where(OrderItem.order_id == order_id)
    if store_id is not None:
        # An item whose shop was never recorded still counts.
        query = query.where(or_(OrderItem.store_id == store_id, OrderItem.store_id.is_(None)))
    return int(db.scalar(query) or 0)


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
    courier.missed_offers = 0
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

    job = trips.job_of(db, delivery) if delivery else []
    trip = trips.trip_of(db, delivery) if delivery else None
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
        item_count=(
            sum(_item_count(db, d.order_id, d.vendor_id) for d in job) if delivery else _item_count(db, order.id)
        ),
        rider_pay_amount=(trip or delivery).rider_pay_amount if delivery else None,
        distance_km=(trip or delivery).distance_km if delivery else None,
        stops=[
            OfferStopRead(name=d.pickup_name, item_count=_item_count(db, d.order_id, d.vendor_id)) for d in job
        ],
        needs_car=any(trips.has_large_item(db, d) for d in job),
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
        # One question at a time. The next is asked once this one is answered, or
        # its minute went by unanswered.
        offers.sort(
            key=lambda o: (
                str(courier.id) in o.missed_courier_ids, o.requested_by != "shop", o.created_at, str(o.id)
            )
        )
        offers = offers[:1]
    return [_serialize_offer(db, offer) for offer in offers]


def _has_own_interest(db: Session, user: User, delivery_id) -> bool:
    from app.services.rider_matching import own_interest

    delivery = db.get(Delivery, delivery_id) if delivery_id else None
    return delivery is not None and any(user.id in own_interest(db, d) for d in trips.job_of(db, delivery))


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
    offered_id = db.scalar(select(DeliveryOffer.delivery_id).where(DeliveryOffer.id == offer_id))
    job = trips.lock_job(db, offered_id) if offered_id is not None else []

    # Then this courier's row, so two claims from the same rider
    # serialise. Counted without it, two parallel claims on two offers both saw
    # zero and the rider held two deliveries (BIZ-037, D16).
    db.execute(select(Courier.id).where(Courier.id == courier.id).with_for_update())
    from app.services.rider_matching import may_take_another

    if not may_take_another(db, courier):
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

    delivery = job[0] if job else None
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

    from app.services.delivery_dispatch_service import give_rider_time_for_the_next
    from app.services.delivery_realtime import queue_assigned

    for index, each in enumerate(job):
        hand_to_rider(
            db, each, courier, "claim", actor_type="courier", actor_user_id=user.id,
            context={"offer_id": str(offer.id)}, tell_shopper=index == 0,
        )
    trips.taken(db, delivery, courier)
    courier.missed_offers = 0
    queue_assigned(db, delivery, by="claim")
    give_rider_time_for_the_next(db, courier)

    db.commit()
    db.refresh(delivery)
    return _serialize_delivery(db, delivery)


def hand_to_rider(
    db: Session, delivery: Delivery, courier: Courier, intent: str, *, actor_type: str, actor_user_id=None,
    context: dict | None = None, tell_shopper: bool = True, pickup_code: str | None = None,
) -> None:
    """One package becomes this rider's, however they came by it."""
    from app.services.delivery_codes import issue_pickup_code
    from app.services.delivery_notifications import tell_rider_found

    delivery.courier_id = courier.id
    delivery.fleet = "vendor" if courier.vendor_id else "odos"
    apply_transition(db, delivery, intent, actor_type=actor_type, actor_user_id=actor_user_id, context=context)
    # Denormalized read path the vendor and admin views already query.
    order = delivery.order
    order.courier_id = courier.id
    order.courier_assigned_at = datetime.now(UTC)
    # The shop's code for this rider's pickup; the rider never sees it.
    issue_pickup_code(delivery, pickup_code)
    db.flush()
    tell_rider_found(db, delivery, shopper=tell_shopper)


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

    intents = [i for i in _INTENT_ORDER if can_apply(i, delivery.status)]
    if delivery.trip_id is not None:
        # Everything is collected before the first door, and a trip that has
        # begun collecting can't be handed back whole.
        if trips.uncollected(db, delivery):
            intents = [i for i in intents if i not in ("start_dropoff", "arrive_at_customer")]
        if any(d.picked_up_at for d in trips.job_of(db, delivery)):
            intents = [i for i in intents if i != "release"]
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
        # Taking a day's run is the rider's own yes, for every order on it.
        return {"vendor": "shop", "courier": "day"}.get(given.actor_type, "odos")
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


def _items_to_check(db: Session, delivery: Delivery) -> list[dict]:
    """What the rider counts at the shop before taking it. No prices."""
    if delivery.status in TERMINAL_STATUSES:
        return []
    rows = db.scalars(
        select(OrderItem).where(
            OrderItem.order_id == delivery.order_id,
            or_(OrderItem.store_id == delivery.vendor_id, OrderItem.store_id.is_(None)),
        )
    )
    return [
        {
            "title": row.title, "quantity": row.quantity,
            "detail": ", ".join(part for part in (row.selected_color, row.selected_size) if part) or None,
        }
        for row in rows
    ]


def _note_from_last_time(db: Session, delivery: Delivery) -> str | None:
    """What another rider wrote about finding this shopper's door."""
    from app.services.delivery_zone_service import haversine_km

    here = trips.door_pin(delivery)
    if here is None or delivery.order.user_id is None:
        return None
    for earlier in db.scalars(
        select(Delivery)
        .join(Order, Order.id == Delivery.order_id)
        .where(
            Order.user_id == delivery.order.user_id, Delivery.place_note.is_not(None), Delivery.id != delivery.id
        )
        .order_by(Delivery.created_at.desc())
        .limit(10)
    ):
        there = trips.door_pin(earlier)
        if there is not None and haversine_km(*here, *there) <= 0.15:
            return earlier.place_note
    return None


def can_leave_behind(db: Session, delivery: Delivery) -> bool:
    """A shop on a longer trip that still isn't ready after the free wait."""
    from app.services.delivery_settlement_service import WAIT_FREE

    return (
        delivery.trip_id is not None
        and delivery.status in ("arrived_at_pickup", "pickup_verification")
        and delivery.arrived_at_pickup_at is not None
        and datetime.now(UTC) - delivery.arrived_at_pickup_at >= WAIT_FREE
        and len({d.vendor_id for d in trips.job_of(db, delivery)}) > 1
    )


def leave_behind(db: Session, user: User, delivery_id: uuid.UUID) -> DeliveryRead | None:
    """The shop isn't ready: ride on with the rest. Its packages get another
    rider, which ODOS pays for, and the shopper pays nothing more."""
    from app.services.delivery_dispatch_service import open_offer
    from app.services.delivery_handover_service import _lock_held_delivery
    from app.services.delivery_notifications import notify_user
    from app.services.delivery_settlement_service import credit_waiting_time, package_for_delivery

    courier = _require_courier(db, user)
    _, delivery = _lock_held_delivery(db, courier, delivery_id)
    if not can_leave_behind(db, delivery):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Give the shop ten minutes first. You're paid for waiting after that.",
        )
    credit_waiting_time(db, delivery)
    for each in trips.same_shop(db, delivery):
        trips.leave_trip(db, each)
        package = package_for_delivery(db, each)
        if package is not None:
            trips.on_its_own(each.order, package)
        apply_transition(
            db, each, "release", actor_type="courier", actor_user_id=user.id, context={"reason": "shop_not_ready"}
        )
        each.courier_id = None
        each.rider_pay_amount = each.rider_pay_breakdown = None
        from app.services.delivery_zone_service import freeze_rider_pay

        freeze_rider_pay(db, each)
        offer = open_offer(db, each, actor_type="system", force_open_pool=True)
        _record_decline(db, user, courier, offer, "handed_back")
        _tell_vendor_rider_released(db, each, "shop_not_ready")
        notify_user(
            db, each.order.user, kind="order_status_update", title="Your order is coming in two parts",
            body=(
                f"{each.pickup_name or 'One shop'} needs more time, so its part of order "
                f"#{each.order.order_number} follows with another rider. You don't pay anything extra."
            ),
            accent="neutral", action_label="Track order", route_type="order", route_target_id=str(each.order_id),
        )
    db.commit()
    return fetch_active_delivery(db, user)


def rate_shop(db: Session, user: User, delivery_id: uuid.UUID, rating: int, tags: list[str]) -> None:
    delivery = _own_delivery(db, _require_courier(db, user), delivery_id)
    if delivery.picked_up_at is None or delivery.fleet != "odos":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Rate the shop once you've collected.")
    for each in trips.same_door(db, delivery) if delivery.trip_id is None else trips.job_of(db, delivery):
        if each.vendor_id == delivery.vendor_id:
            each.shop_rating, each.shop_rating_tags = rating, tags or None
    db.commit()


def leave_place_note(db: Session, user: User, delivery_id: uuid.UUID, note: str) -> None:
    delivery = _own_delivery(db, _require_courier(db, user), delivery_id)
    if delivery.arrived_at_customer_at is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Write this once you've been there.")
    delivery.place_note = note.strip() or None
    db.commit()


def trip_view(db: Session, delivery: Delivery) -> TripRead | None:
    """The whole list of stops, for the rider: shops first, then doors."""
    trip = trips.trip_of(db, delivery)
    if trip is None:
        return None
    job = trips.members(db, trip)
    shops: dict[str | None, list[Delivery]] = {}
    doors: dict[uuid.UUID, list[Delivery]] = {}
    for d in job:
        shops.setdefault(d.vendor_id, []).append(d)
        doors.setdefault(d.order_id, []).append(d)
    # Who the customers are, and exactly where, only once it is all on the bike.
    all_collected = not any(d.status in trips.BEFORE_PICKUP | trips.UNCLAIMED for d in job)
    stops = [
        TripStopRead(
            kind="shop", delivery_id=group[0].id, name=group[0].pickup_name, area=group[0].pickup_address,
            latitude=group[0].pickup_latitude, longitude=group[0].pickup_longitude,
            packages=sorted(_package_number(job, d) for d in group), parts=_parts(job, group),
            item_count=sum(_item_count(db, d.order_id, d.vendor_id) for d in group),
            state="done" if all(d.picked_up_at for d in group) else "todo",
        )
        for group in shops.values()
    ]
    for group in sorted(doors.values(), key=lambda g: g[0].dropoff_stop):
        # Without what the customer sent back: the rider hands over the rest.
        kept = [d for d in group if d.status not in trips.GOING_BACK | {"returned", "cancelled"}] or group
        first = group[0]
        name = (first.order.address_full_name or "").strip().split(" ")[0] or None
        stops.append(
            TripStopRead(
                kind="door", delivery_id=first.id, name=name if all_collected else None, area=first.dropoff_area,
                latitude=first.dropoff_latitude if all_collected else None,
                longitude=first.dropoff_longitude if all_collected else None,
                packages=sorted(_package_number(job, d) for d in kept), parts=_parts(job, kept),
                item_count=sum(_item_count(db, d.order_id, d.vendor_id) for d in kept),
                state=_door_state(group), earned=_earned(group),
            )
        )
    todo = next((s for s in stops if s.state == "todo"), None)
    if todo is not None:
        todo.state = "next"
    return TripRead(
        id=trip.id, kind=trip.kind, status=trip.status, rider_pay_amount=trip.rider_pay_amount,
        distance_km=trip.distance_km, stops=stops, earned=_earned(job),
        done=sum(1 for s in stops if s.state in ("done", "failed")), total=len(stops),
    )


def _parts(job: list[Delivery], group: list[Delivery]) -> list[TripPartRead]:
    parts = [
        TripPartRead(
            delivery_id=d.id, number=_package_number(job, d), shop=d.pickup_name, order_number=d.order.order_number
        )
        for d in group
    ]
    return sorted(parts, key=lambda part: part.number)


def _package_number(job: list[Delivery], delivery: Delivery) -> int:
    """The number written on the package. The last to be delivered is packed
    first, so number 1 ends up on top."""
    ordered = sorted(job, key=lambda d: (d.dropoff_stop, d.pickup_stop, str(d.id)))
    return ordered.index(delivery) + 1


def _earned(group: list[Delivery]) -> float:
    return round(sum(float(d.rider_pay_amount or 0) for d in group if d.status == "delivered"), 2)


def _door_state(group: list[Delivery]) -> str:
    states = {d.status for d in group}
    if states <= TERMINAL_STATUSES or states <= trips.GOING_BACK | TERMINAL_STATUSES:
        return "done" if "delivered" in states else "failed"
    return "retry" if "customer_unavailable" in states else "todo"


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
    from app.services.delivery_settlement_service import extra_pay, failed_trip_needs_review, failed_trip_pay
    from app.services.delivery_steps import rider_step

    order = delivery.order
    revealed = delivery.status in DROPOFF_REVEALED
    first_name = (order.address_full_name or "").strip().split(" ")[0] or None
    store = db.get(Store, delivery.vendor_id) if delivery.vendor_id else None
    items = _item_count(db, order.id, delivery.vendor_id)
    sizes = trips.item_sizes(db, delivery)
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
        extra_pay=extra_pay(db, delivery),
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
        package=RiderPackageRead(
            item_count=items,
            size_hint="large" if "large" in sizes else "medium" if "medium" in sizes else _size_hint(items),
            items=_items_to_check(db, delivery),
        ),
        trip=trip_view(db, delivery),
        receiver_name=order.receiver_name if revealed else None,
        place_note=_note_from_last_time(db, delivery) if revealed else None,
        waiting_since=(
            delivery.arrived_at_pickup_at if delivery.status in ("arrived_at_pickup", "pickup_verification") else None
        ),
        can_leave_behind=can_leave_behind(db, delivery),
        can_rate_shop=delivery.shop_rating is None and delivery.picked_up_at is not None and delivery.fleet == "odos",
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
    """The step the rider is on: the next shop or door, one at a time."""
    delivery = trips.next_step(db, _require_courier(db, user))
    return _serialize_delivery(db, delivery) if delivery else None


def fetch_delivery(db: Session, user: User, delivery_id: uuid.UUID) -> DeliveryTimelineRead:
    courier = _require_courier(db, user)
    delivery = _own_delivery(db, courier, delivery_id)
    events = db.scalars(
        select(DeliveryEvent)
        .where(DeliveryEvent.delivery_id == delivery.id)
    ).all()
    # Steps saved together share one time: then the order of the steps, and the pay after the step it is for.
    steps = [s.value for s in DeliveryStatus]
    events = sorted(events, key=lambda e: (
        e.occurred_at, steps.index(e.to_status) if e.to_status in steps else 0, e.event.startswith("rider_"),
    ))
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


#: Steps that mean "I'm off to the customer".
_TO_THE_DOOR = frozenset({"start_dropoff", "arrive_at_customer", "begin_delivery_verification"})


def _moves_together(
    db: Session, delivery: Delivery, intent: str, payload: DeliveryIntentRequest
) -> list[Delivery]:
    if intent in ("start_pickup", "arrive_at_pickup", "begin_pickup_verification"):
        return trips.same_shop(db, delivery)
    if intent == "release":
        return trips.job_of(db, delivery)
    if intent == "start_return" or (intent == "fail_delivery" and payload.only_this):
        return [delivery]
    return trips.same_door(db, delivery)


def _apply_step(
    db: Session, user: User, courier: Courier, delivery: Delivery, intent: str,
    payload: DeliveryIntentRequest, context: dict,
) -> None:
    apply_transition(
        db, delivery, intent, actor_type="courier", actor_user_id=user.id, context=context or None
    )
    if intent in {"fail_delivery", "report_customer_unavailable"}:
        # Taking it back needs no second explanation of the same problem.
        if payload.note or payload.reason != delivery.failure_reason:
            delivery.failure_note = payload.note
        delivery.failure_reason = payload.reason
        delivery.attempt_count = (delivery.attempt_count or 0) + 1
        # This attempt's code is dead; a later attempt gets a new one.
        from app.services.delivery_codes import end_dropoff_attempt

        end_dropoff_attempt(db, delivery, outcome="failed", reason=payload.reason or intent)
    if intent == "fail_delivery":
        # The package is in the rider's hands, so failing it means taking it
        # back. Without this the delivery stopped here for good.
        from app.services.delivery_return_service import send_back

        send_back(db, delivery)
    elif intent == "arrive_at_pickup":
        from app.services.delivery_settlement_service import note_shop_arrival

        note_shop_arrival(delivery, courier)
        delivery.arrived_at_pickup_at = delivery.arrived_at_pickup_at or datetime.now(UTC)
    elif intent == "arrive_at_customer":
        from app.services.delivery_settlement_service import note_arrival

        note_arrival(delivery, courier)
    elif intent == "release":
        # The order's denormalized pointer has to let go too, or the vendor view
        # keeps naming a rider who walked away.
        delivery.courier_id = None
        delivery.order.courier_id = None
        delivery.order.courier_assigned_at = None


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

    if intent in _TO_THE_DOOR and trips.uncollected(db, delivery):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Collect from every shop on this trip before you ride to the customer.",
        )
    if intent == "release" and any(d.picked_up_at for d in trips.job_of(db, delivery)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You already have packages from this trip. If you can't go on, tell ODOS you broke down.",
        )

    previous_status = delivery.status
    if intent == "start_dropoff" and previous_status == "customer_unavailable":
        from app.services.delivery_handover_service import refuse_another_attempt

        refuse_another_attempt(db, delivery)
    # The tapped package decides whether this may happen; the ones it is true
    # for as well (same shop, same door, whole trip) follow it.
    for each in _moves_together(db, delivery, intent, payload):
        if each is delivery or can_apply(intent, each.status):
            _apply_step(db, user, courier, each, intent, payload, context)

    from app.services import delivery_notifications as tell

    if intent == "fail_delivery":
        tell.tell_shopper_failed(db, delivery)
    elif intent == "report_customer_unavailable":
        tell.tell_shopper_missed(db, delivery)
    elif intent == "arrive_at_pickup":
        tell.tell_vendor_rider_arrived(db, delivery)
    elif intent == "arrive_at_customer":
        tell.tell_shopper_arrived(db, delivery)

    if intent == "start_dropoff" and previous_status == "customer_unavailable":
        from app.services.delivery_handover_service import start_new_attempt

        start_new_attempt(db, delivery, rider=user)

    if intent == "release":
        # Handing it back: it returns to the pool and stops being this rider's.
        # "Goes to the pool again" is what release promised: it used to leave
        # the delivery in pending_assignment with no offer, visible to nobody,
        # and tell nobody (BIZ-038, D16).
        from app.services.delivery_dispatch_service import open_offer, widen_if_all_said_no

        job = trips.job_of(db, delivery)
        trips.let_go(db, delivery)
        offer = open_offer(db, delivery, actor_type="system")
        # To other riders: the one who just gave it up isn't asked again.
        _record_decline(db, user, courier, offer, "handed_back")
        db.flush()
        widen_if_all_said_no(db, offer)
        for each in job:
            _tell_vendor_rider_released(db, each, payload.reason, payload.note)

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
        from app.services.delivery_dispatch_service import give_rider_time_for_the_next, widen_if_all_said_no

        widen_if_all_said_no(db, offer)
        courier.missed_offers = 0
        give_rider_time_for_the_next(db, courier)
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
    step = trips.next_step(db, courier)
    active = step.id if step else None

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
        **_home_extras(db, courier),
    )


def _home_extras(db: Session, courier: Courier) -> dict:
    from app.models import CourierWallet
    from app.schemas.courier import HelpRead, RiderLevel
    from app.services.day_run_service import level_of, next_level, run_for
    from app.services.rider_help_service import help_view

    if courier.vendor_id is not None:
        return {}
    now = datetime.now(UTC)
    help_ = help_view(db, courier)
    level, limit = level_of(courier)
    following = next_level(courier)
    wallet = db.scalar(select(CourierWallet).where(CourierWallet.courier_id == courier.id))
    return {
        "next_job": _job_after_this_one(db, courier),
        "run_waiting": run_for(db, courier) is not None,
        "help": HelpRead(**help_) if help_ else None,
        "level": RiderLevel(
            level=level, goods_limit=limit, next_level=following[0] if following else None,
            deliveries_to_next=following[1] if following else None,
        ),
        "heading_home_until": courier.heading_until if courier.heading_until and courier.heading_until > now else None,
        "auto_cashout": courier.auto_cashout,
        "can_auto_cashout": bool(wallet and wallet.payout_account_number),
    }


def _job_after_this_one(db: Session, courier: Courier) -> str | None:
    step = trips.next_step(db, courier)
    if step is None:
        return None
    this = step.trip_id or step.id
    later = db.scalars(
        select(Delivery).where(Delivery.courier_id == courier.id, Delivery.status.in_(ACTIVE_STATUSES))
        .order_by(Delivery.accepted_at, Delivery.pickup_stop)
    )
    return next((d.pickup_name or "Another delivery" for d in later if (d.trip_id or d.id) != this), None)


def head_home(db: Session, courier: Courier, latitude, longitude, minutes: int) -> None:
    from datetime import timedelta

    courier.heading_latitude, courier.heading_longitude = latitude, longitude
    courier.heading_until = datetime.now(UTC) + timedelta(minutes=minutes) if latitude is not None else None
    db.commit()


def run_offer(db: Session, courier: Courier):
    from app.models import DeliveryZone
    from app.schemas.courier import RunOfferRead
    from app.services.day_run_service import run_for

    trip = run_for(db, courier)
    if trip is None:
        return None
    job = trips.members(db, trip)
    zone = db.get(DeliveryZone, trip.zone_id) if trip.zone_id else None
    return RunOfferRead(
        trip=trip_view(db, job[0]), area=zone.name if zone else "", respond_by=trip.respond_by,
        orders=len({d.order_id for d in job}), shops=len({d.vendor_id for d in job}),
        pay_breakdown=trip.rider_pay_breakdown,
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
