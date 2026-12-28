"""Creating deliveries and putting them in front of riders.

Before this existed, nothing in the codebase ever constructed a DeliveryOffer
row -- `grep -rn "DeliveryOffer("` returned only the class definition -- so the
rider app's pool was guaranteed to be empty in production no matter how well
the claim path worked.

The entry point is a vendor explicitly asking ODOS to deliver an order. That is
deliberately opt-in rather than automatic on every order: today a vendor
dispatches to their own rider and `delivery_status` goes straight to
out_for_delivery, and that flow is live. Making every `ready` order jump into
the courier pool would change the meaning of an existing action for every
vendor on the platform. Opt-in leaves the existing path exactly as it is.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from fastapi import status as http_status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    TERMINAL_STATUSES,
    Courier,
    Delivery,
    DeliveryEvent,
    DeliveryOffer,
    DeliveryStatus,
    Order,
    OrderItem,
    Store,
    User,
)
from app.models.courier import COURIER_ACTIVE
from app.services.delivery_state_machine import apply_transition, can_apply
from app.services.delivery_zone_service import dropoff_pin_for_order, freeze_rider_pay
from app.services.rider_matching import candidates, next_round

logger = logging.getLogger(__name__)

#: Store.delivery_mode values.
MODE_OWN = "own"
MODE_ODOS = "odos"
MODE_HYBRID = "hybrid"
DELIVERY_MODES = (MODE_OWN, MODE_ODOS, MODE_HYBRID)

FLEET_ODOS = "odos"
FLEET_VENDOR = "vendor"

#: How long a rider has to answer an offer. Unanswered, the same offer is put
#: up again (so whoever declined it isn't asked twice) for as long as we search.
OFFER_SECONDS = 60
#: How long that goes on before the offer is retired: the shop's own riders give
#: way to the ODOS pool, and a pool search ends with the shop and dispatch told.
OFFER_SLA_MINUTES = 15


def _order_store(db: Session, order: Order) -> Store | None:
    """The store this order is collected from.

    ODOS orders can in principle span vendors; a delivery leg belongs to one
    store, so this takes the first item's store. Multi-store orders become
    multiple deliveries later -- the model already allows it (one delivery row
    per leg), this function is simply where that decision will be made.
    """
    store_id = db.scalar(
        select(OrderItem.store_id)
        .where(OrderItem.order_id == order.id, OrderItem.store_id.is_not(None))
        .order_by(OrderItem.created_at.asc())
        .limit(1)
    )
    if not store_id:
        return None
    return db.get(Store, store_id)


def active_delivery_for_order(
    db: Session, order_id: uuid.UUID, *, store_id: str | None = None
) -> Delivery | None:
    """`store_id` narrows it to the run collecting from that shop."""
    query = select(Delivery).where(Delivery.order_id == order_id, Delivery.status.not_in(TERMINAL_STATUSES))
    if store_id is not None:
        query = query.where(or_(Delivery.vendor_id == store_id, Delivery.vendor_id.is_(None)))
    return db.scalar(query.limit(1))


def refuse_while_cancellation_is_open(order: Order) -> None:
    """The shopper asked to cancel and nobody has answered. Sending it out now
    would leave a refund to approve for goods already at their door."""
    if (order.cancellation_status or "") == "requested":
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                "The customer asked to cancel this order. The shop has to accept or decline that "
                "before it goes out."
            ),
        )


def withdraw_unclaimed_delivery(db: Session, delivery: Delivery) -> None:
    """The shop is sending this order out itself, so stop offering it: a rider
    who took it later would ride to a shop with nothing to collect.

    Raises 409 if a rider has it, also one who claimed it a moment ago. The
    caller commits.
    """
    # The caller holds the order, which a claim takes first too: whoever locks it first wins.
    offers = db.scalars(
        select(DeliveryOffer)
        .where(DeliveryOffer.delivery_id == delivery.id, DeliveryOffer.status == "open")
        .with_for_update()
    ).all()
    db.refresh(delivery, with_for_update=True)
    if delivery.courier_id is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="An ODOS rider is collecting this order. Release the delivery before dispatching it yourself.",
        )
    now = datetime.now(UTC)
    for offer in offers:
        offer.status = "closed"
        offer.closed_reason = "shop_dispatched"
        offer.closed_at = now
    if can_apply("cancel", delivery.status):
        apply_transition(
            db, delivery, "cancel", actor_type="system", context={"reason": "the shop dispatched it"}
        )


def create_delivery_for_order(
    db: Session, order: Order, *, actor: User, actor_type: str = "vendor"
) -> Delivery:
    """Create the fulfilment record for an order, or return the live one.

    Snapshots both addresses at creation. `dropoff_area` (city, region) is what
    a rider may see before claiming; `dropoff_address` (full street) is
    released only once they hold it. Splitting them here is what lets the read
    path enforce that boundary instead of trusting a client to redact.
    """
    # The order's state first: returning the existing delivery before this
    # check let a vendor re-offer a cancelled order to the pool (BIZ-035).
    if order.status in {"cancelled", "refunded", "expired", "payment_failed"}:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="This order can no longer be delivered.",
        )
    refuse_while_cancellation_is_open(order)
    if order.payment_status != "paid":
        # An unpaid order's delivery survived its expiry (BIZ-039).
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="This order hasn't been paid for yet.",
        )

    existing = active_delivery_for_order(db, order.id)
    if existing:
        return existing
    if order.delivery_status == "delivered" or order.status == "delivered":
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="This order has already been delivered.",
        )

    store = _order_store(db, order)
    dropoff_latitude, dropoff_longitude = dropoff_pin_for_order(db, order)
    delivery = Delivery(
        order_id=order.id,
        vendor_id=store.id if store else None,
        dropoff_latitude=dropoff_latitude,
        dropoff_longitude=dropoff_longitude,
        status=DeliveryStatus.PENDING_ASSIGNMENT.value,
        pickup_name=store.title if store else None,
        pickup_address=store.address if store else None,
        pickup_latitude=store.latitude if store else None,
        pickup_longitude=store.longitude if store else None,
        dropoff_area=", ".join(
            part for part in (order.address_city, order.address_region) if part
        )
        or None,
        dropoff_address=", ".join(
            part
            for part in (order.address_street, order.address_city, order.address_region)
            if part
        )
        or None,
    )
    # Rider pay is priced now and frozen: a later zone edit must never move
    # what a rider was promised for this run.
    freeze_rider_pay(db, delivery)
    db.add(delivery)
    db.flush()

    db.add(
        _event(
            delivery,
            event="created",
            actor_type=actor_type,
            actor_user_id=actor.id,
            context={"order_number": order.order_number},
        )
    )
    return delivery


def _event(delivery: Delivery, **kwargs):
    return DeliveryEvent(delivery_id=delivery.id, **kwargs)


def _has_dedicated_fleet(db: Session, vendor_id: str | None) -> bool:
    """Does this vendor run their own riders on ODOS -- any that may work?

    Suspended riders (including ones the vendor removed) do not count: an
    offer scoped to a fleet nobody in it can claim is an offer nobody sees.
    """
    if not vendor_id:
        return False
    return bool(
        db.scalar(
            select(Courier.id)
            .where(Courier.vendor_id == vendor_id, Courier.status == COURIER_ACTIVE)
            .limit(1)
        )
    )


def store_delivery_mode(store: Store | None) -> str:
    mode = getattr(store, "delivery_mode", None) or MODE_OWN
    return mode if mode in DELIVERY_MODES else MODE_OWN


def open_offer(
    db: Session,
    delivery: Delivery,
    *,
    actor: User | None = None,
    actor_type: str = "system",
    force_open_pool: bool = False,
    ask: Courier | None = None,
) -> DeliveryOffer:
    """Put a delivery in front of riders.

    Two fields named vendor_id, meaning different things -- this is the exact
    place that distinction has to be got right:

      Delivery.vendor_id      which store the goods are collected from. Always set.
      DeliveryOffer.vendor_id who is allowed to take it. Set => that vendor's
                              own riders only. NULL => the ODOS open pool.

    Copying the first into the second (which an earlier version of this
    function did) scopes every offer to a vendor and leaves the open pool
    permanently empty -- the same class of bug as never creating offers at all,
    just harder to see.

    So the rule is explicit: a vendor that runs its own fleet gets first
    refusal; everyone else's work goes straight to the open pool. When a
    vendor-scoped offer expires unclaimed it escalates to the open pool rather
    than stalling, which is what "an order cannot sit unclaimed" requires.

    A delivery can be offered many times over its life. The partial unique
    index on (delivery_id) WHERE status='open' stops two open offers for the
    same delivery existing at once, so this doesn't police that itself -- but
    it does close any offer still open, so a retry never trips the index.

    An offer to the ODOS pool goes out in rounds, nearest riders first
    (rider_matching). `ask` puts it to one ODOS rider the shop picked; if they
    don't take it, the rounds follow.
    """
    now = datetime.now(UTC)

    stale = db.scalars(
        select(DeliveryOffer).where(
            DeliveryOffer.delivery_id == delivery.id, DeliveryOffer.status == "open"
        )
    ).all()
    for offer in stale:
        offer.status = "closed"
        offer.closed_reason = "superseded"
        offer.closed_at = now

    if delivery.status == DeliveryStatus.PENDING_ASSIGNMENT.value:
        apply_transition(
            db,
            delivery,
            "offer",
            actor_type=actor_type,
            actor_user_id=actor.id if actor else None,
        )

    # Who gets first refusal follows the shop's delivery mode:
    #   odos    ODOS riders only, always.
    #   hybrid  the shop's own riders first, widened to ODOS riders after
    #           hybrid_fallback_minutes by widen_hybrid_offers().
    #   own     unchanged from before modes existed: the shop's own riders if
    #           it has any on the app, else the ODOS pool; an unclaimed
    #           vendor-scoped offer escalates at SLA expiry.
    store = db.get(Store, delivery.vendor_id) if delivery.vendor_id else None
    mode = store_delivery_mode(store)
    if force_open_pool or ask is not None or mode == MODE_ODOS:
        scope_to_vendor = None
    else:
        scope_to_vendor = (
            delivery.vendor_id if _has_dedicated_fleet(db, delivery.vendor_id) else None
        )

    offer = DeliveryOffer(
        order_id=delivery.order_id,
        delivery_id=delivery.id,
        vendor_id=scope_to_vendor,
        status="open",
        sla_deadline=now + timedelta(seconds=OFFER_SECONDS),
    )
    if ask is not None:
        offer.invited_courier_ids, offer.requested_by = [str(ask.id)], "shop"
    elif scope_to_vendor is None:
        # Nearest first (rider_matching). A shop's own few riders are all asked at once.
        offer.round, offer.invited_courier_ids = next_round(db, delivery, now=now)
    db.add(offer)
    if delivery.courier_id is None:
        delivery.fleet = FLEET_VENDOR if scope_to_vendor else FLEET_ODOS
    db.flush()
    if force_open_pool:
        _keep_hidden_from_who_handed_back(db, delivery, offer)
    # Riders who would see it in their pool hear about it (after commit).
    from app.services.delivery_realtime import queue_offered

    queue_offered(db, offer)
    return offer


def _keep_hidden_from_who_handed_back(db: Session, delivery: Delivery, offer: DeliveryOffer) -> None:
    """The same round going on to more riders isn't a new question for the one
    who just gave the delivery up."""
    gave_up = db.scalars(
        select(DeliveryEvent)
        .where(
            DeliveryEvent.delivery_id == delivery.id,
            DeliveryEvent.event == "offer_declined",
            DeliveryEvent.context["reason"].astext == "handed_back",
        )
        .order_by(DeliveryEvent.occurred_at.desc())
    ).first()
    if gave_up is None:
        return
    db.add(
        _event(
            delivery,
            event="offer_declined",
            from_status=delivery.status,
            to_status=delivery.status,
            actor_type="courier",
            actor_user_id=gave_up.actor_user_id,
            context={**gave_up.context, "offer_id": str(offer.id)},
        )
    )
    db.flush()


def request_courier_for_order(db: Session, order: Order, *, actor: User) -> Delivery:
    """Vendor-facing entry point: 'ODOS, please deliver this one.'

    Creates the delivery, and offers it immediately if the order is already
    packed. If it isn't yet, the offer is created the moment the vendor marks
    it ready -- see offer_ready_order.
    """
    refuse_if_it_spans_shops(db, order)
    delivery = create_delivery_for_order(db, order, actor=actor)

    if (
        order.vendor_status in {"ready", "out_for_delivery"}
        and delivery.status == DeliveryStatus.PENDING_ASSIGNMENT.value
    ):
        open_offer(db, delivery, actor=actor, actor_type="vendor")

    return delivery


def refuse_if_it_spans_shops(db: Session, order: Order) -> None:
    stores = db.scalars(
        select(OrderItem.store_id).where(OrderItem.order_id == order.id, OrderItem.store_id.is_not(None)).distinct()
    ).all()
    owners = {item.vendor_user_id for item in order.items if item.vendor_user_id}
    if len(stores) > 1 or len(owners) > 1:
        # One delivery collects from one place. The first shop asking used to send
        # the rider to whichever shop's item was added first.
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                "This order has items from more than one shop, and a rider on the ODOS app can only "
                "collect from one. Please send your part out yourself."
            ),
        )


def _single_store_for_order(db: Session, order: Order) -> Store | None:
    """The order's store when every item comes from one store, else None.

    A delivery collects from one place. An order spanning shops stays on the
    shops' own dispatch until multi-leg deliveries exist, rather than sending
    one rider to the first shop and stranding the rest.
    """
    store_ids = set(
        db.scalars(
            select(OrderItem.store_id).where(
                OrderItem.order_id == order.id, OrderItem.store_id.is_not(None)
            )
        ).all()
    )
    if len(store_ids) != 1:
        return None
    return db.get(Store, next(iter(store_ids)))


def offer_ready_order(db: Session, order: Order, *, actor: User) -> DeliveryOffer | None:
    """Called when a vendor moves an order to `ready`.

    For a shop in `own` mode this does nothing unless the vendor already asked
    ODOS to deliver this order -- the existing vendor-dispatch flow stays
    byte-for-byte unchanged. For `odos` and `hybrid` shops it creates the
    delivery (if there isn't a live one) and opens the offer, scoped by mode in
    open_offer.

    Idempotent: a live delivery that is already offered or held is left alone,
    so marking ready twice never produces a second open offer.
    """
    delivery = active_delivery_for_order(db, order.id)
    if delivery is None:
        store = _single_store_for_order(db, order)
        if store_delivery_mode(store) == MODE_OWN:
            return None
        if not settings.courier_dispatch_enabled:
            return None
        if order.payment_status != "paid" or order.status in {
            "cancelled",
            "refunded",
            "expired",
            "payment_failed",
        }:
            # Never fail the vendor's "ready" action over a delivery that
            # cannot exist yet; the order stays on the shop's own flow.
            return None
        delivery = create_delivery_for_order(db, order, actor=actor, actor_type="vendor")
    if delivery.status != DeliveryStatus.PENDING_ASSIGNMENT.value:
        return None
    return open_offer(db, delivery, actor=actor, actor_type="vendor")


def widen_hybrid_offers(db: Session, *, now: datetime | None = None) -> int:
    """Hand unclaimed hybrid offers to ODOS riders after the shop's fallback.

    A hybrid shop's own riders get first refusal for `hybrid_fallback_minutes`.
    After that the vendor-scoped offer is closed (closed_reason "widened") and a
    pool offer replaces it in the same transaction, with a DeliveryEvent saying
    so. The partial unique index on open offers per delivery guarantees there
    are never two open at once; closing first and flushing keeps us inside it.

    Rows are taken FOR UPDATE SKIP LOCKED so a rider claiming the vendor offer
    at this very moment wins cleanly instead of racing the sweep.
    """
    now = now or datetime.now(UTC)
    candidates = db.execute(
        select(DeliveryOffer, Store)
        .join(Delivery, Delivery.id == DeliveryOffer.delivery_id)
        .join(Store, Store.id == DeliveryOffer.vendor_id)
        .where(
            DeliveryOffer.status == "open",
            DeliveryOffer.vendor_id.is_not(None),
            Store.delivery_mode == MODE_HYBRID,
            Delivery.status == DeliveryStatus.OFFERED.value,
        )
        .with_for_update(of=DeliveryOffer, skip_locked=True)
    ).all()

    widened = 0
    for offer, store in candidates:
        fallback = timedelta(minutes=int(store.hybrid_fallback_minutes or 10))
        created = offer.created_at
        if created is None or created.tzinfo is None:
            continue
        if created + fallback > now:
            continue
        delivery = db.get(Delivery, offer.delivery_id)
        if delivery is None:
            continue
        offer.status = "closed"
        offer.closed_reason = "widened"
        offer.closed_at = now
        db.flush()
        pool_offer = open_offer(db, delivery, actor_type="system", force_open_pool=True)
        db.add(
            _event(
                delivery,
                event="widened_to_odos_pool",
                from_status=delivery.status,
                to_status=delivery.status,
                actor_type="system",
                context={
                    "from_offer_id": str(offer.id),
                    "offer_id": str(pool_offer.id),
                    "after_minutes": int(store.hybrid_fallback_minutes or 10),
                },
            )
        )
        widened += 1

    if widened:
        db.flush()
    return widened


def ask_more_riders(db: Session, offer: DeliveryOffer, *, now: datetime | None = None) -> bool:
    """Widen an offer nobody has taken to the next round of riders. False when
    everyone has been asked already."""
    from app.services.delivery_realtime import queue_offered

    if offer.invited_courier_ids is None or offer.vendor_id is not None:
        return False
    delivery = db.get(Delivery, offer.delivery_id)
    now = now or datetime.now(UTC)
    asked = list(offer.invited_courier_ids)
    offer.round, offer.invited_courier_ids = next_round(
        db, delivery, after=offer.round, invited=asked, now=now
    )
    offer.sla_deadline = now + timedelta(seconds=OFFER_SECONDS)
    db.flush()
    queue_offered(db, offer, again=True, already_rung=asked)
    return True


def widen_if_all_said_no(db: Session, offer: DeliveryOffer) -> None:
    """Nobody left who might say yes: don't make the shop wait out the minute."""
    if offer.status != "open" or offer.invited_courier_ids is None:
        return
    delivery = db.get(Delivery, offer.delivery_id)
    if delivery is None:
        return
    invited = set(offer.invited_courier_ids)
    if not any(str(c.courier.id) in invited and not c.declined for c in candidates(db, delivery)):
        ask_more_riders(db, offer)


def _search_ends(db: Session, offer: DeliveryOffer) -> datetime:
    minutes = OFFER_SLA_MINUTES
    if offer.vendor_id is not None:
        store = db.get(Store, offer.vendor_id)
        if store_delivery_mode(store) == MODE_HYBRID:
            # widen_hybrid_offers moves these on, so never before its fallback.
            minutes = max(minutes, int(store.hybrid_fallback_minutes or 0) + 1)
    return offer.created_at + timedelta(minutes=minutes)


def expire_stale_offers(db: Session, *, now: datetime | None = None) -> int:
    """Put unanswered offers up again, and retire the ones we've searched long
    enough for.

    An expired offer sends its delivery back to pending_assignment rather than
    killing it: 'an order cannot sit unclaimed' means it needs to become
    visible to admin assignment, not disappear. Returns how many were retired.
    """
    from app.services.delivery_realtime import queue_offered

    now = now or datetime.now(UTC)
    stale = db.scalars(
        select(DeliveryOffer)
        .where(DeliveryOffer.status == "open", DeliveryOffer.sla_deadline < now)
        .with_for_update(skip_locked=True)
    ).all()

    retired = 0
    for offer in stale:
        if now < _search_ends(db, offer):
            if ask_more_riders(db, offer, now=now):
                continue
            offer.sla_deadline = now + timedelta(seconds=OFFER_SECONDS)
            queue_offered(db, offer, again=True)
            continue
        retired += 1
        offer.status = "expired"
        offer.closed_reason = "expired"
        offer.closed_at = now
        delivery = db.get(Delivery, offer.delivery_id) if offer.delivery_id else None
        if delivery and delivery.status == DeliveryStatus.OFFERED.value:
            apply_transition(
                db,
                delivery,
                "expire_offer",
                actor_type="system",
                context={"offer_id": str(offer.id)},
            )
            if offer.vendor_id is not None:
                # A vendor's own riders had first refusal and didn't take it.
                # Escalate to the open pool instead of leaving it to stall --
                # an order must not sit unclaimed.
                open_offer(db, delivery, actor_type="system", force_open_pool=True)
            else:
                # Nothing offers it again on its own, so someone has to know.
                from app.services.delivery_notifications import tell_no_rider

                tell_no_rider(db, delivery)

    if stale:
        # Flush, don't commit: the caller owns the transaction, but a caller
        # that re-reads these rows in the same session must see the change.
        db.flush()
    return retired


def process_stale_offer_expiry() -> None:
    """Scheduled entry point for expire_stale_offers (D16, BIZ-038).

    It existed but was never scheduled: an offer unclaimed past its SLA hid
    from the pool while its delivery stayed `offered`, and nothing re-offered
    it.
    """
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        # Widen first: a hybrid offer past its fallback should become a pool
        # offer, not an expired one.
        widen_hybrid_offers(db)
        expire_stale_offers(db)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
