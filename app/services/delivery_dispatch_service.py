"""Creating deliveries and putting them in front of riders.

A delivery is one shop's package. Several may form one trip (trip_service); they
are then offered, taken and handed back together.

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
    OrderPackage,
    Store,
    User,
)
from app.models.courier import COURIER_ACTIVE
from app.services import trip_service as trips
from app.services.delivery_state_machine import apply_transition, can_apply
from app.services.delivery_zone_service import dropoff_pin_for_order, freeze_rider_pay
from app.services.order_state_service import HOLDS_MONEY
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
        .where(
            DeliveryOffer.delivery_id.in_([d.id for d in trips.job_of(db, delivery)]),
            DeliveryOffer.status == "open",
        )
        .with_for_update()
    ).all()
    db.refresh(delivery, with_for_update=True)
    if delivery.courier_id is not None:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="A rider is collecting this order. Ask for another rider first if you want to send it yourself.",
        )
    now = datetime.now(UTC)
    for offer in offers:
        offer.status = "closed"
        offer.closed_reason = "shop_dispatched"
        offer.closed_at = now
    if can_apply("cancel", delivery.status):
        trip_id = delivery.trip_id
        trips.leave_trip(db, delivery)
        apply_transition(
            db, delivery, "cancel", actor_type="system", context={"reason": "the shop dispatched it"}
        )
        db.flush()
        trips.reoffer_rest(db, trip_id)


def _only_package(db: Session, order: Order) -> OrderPackage:
    from app.services.order_package_service import ensure_packages

    live = [p for p in ensure_packages(db, order) if p.vendor_status != "cancelled"]
    if len(live) != 1:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="This order comes from more than one shop. Choose which shop's part to send.",
        )
    return live[0]


def create_delivery_for_order(
    db: Session, order: Order, *, actor: User | None, actor_type: str = "vendor"
) -> Delivery:
    """create_delivery_for_package for an order with a single shop."""
    return create_delivery_for_package(db, order, _only_package(db, order), actor=actor, actor_type=actor_type)


def create_delivery_for_package(
    db: Session, order: Order, package: OrderPackage, *, actor: User | None, actor_type: str = "vendor"
) -> Delivery:
    """Create the fulfilment record for one shop's package, or return the live one.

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
    if order.payment_status not in HOLDS_MONEY:
        # An unpaid order's delivery survived its expiry (BIZ-039).
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="This order hasn't been paid for yet.",
        )
    if order.delivery_method == "collect":
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail="The customer is collecting this order from the shop, so it needs no rider.",
        )

    existing = active_delivery_for_order(db, order.id, store_id=package.store_id)
    if existing:
        return existing
    if package.delivery_status == "delivered" or order.status == "delivered":
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="This order has already been delivered.",
        )

    store = db.get(Store, package.store_id) if package.store_id else None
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
            for part in (order.address_line, order.address_city, order.address_region)
            if part
        )
        or None,
        service="day" if order.deliver_on and order.delivery_method == "economy" else "fast",
        deliver_on=order.deliver_on,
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
            actor_user_id=actor.id if actor else None,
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
    # A trip is offered whole, through the delivery collected first.
    job = trips.job_of(db, delivery)
    if len(job) > 1:
        delivery, force_open_pool = job[0], True

    stale = db.scalars(
        select(DeliveryOffer).where(
            DeliveryOffer.delivery_id.in_([d.id for d in job]), DeliveryOffer.status == "open"
        )
    ).all()
    for offer in stale:
        offer.status = "closed"
        offer.closed_reason = "superseded"
        offer.closed_at = now

    for each in job:
        if each.status == DeliveryStatus.PENDING_ASSIGNMENT.value:
            apply_transition(
                db,
                each,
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
    for each in job:
        if each.courier_id is None:
            each.fleet = FLEET_VENDOR if scope_to_vendor else FLEET_ODOS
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


def package_of(db: Session, order: Order, vendor: User) -> OrderPackage:
    from app.services.order_package_service import ensure_packages, package_for_vendor

    ensure_packages(db, order)
    package = package_for_vendor(db, order, vendor.id)
    return package if package is not None else _only_package(db, order)


def request_courier_for_order(db: Session, order: Order, *, actor: User) -> Delivery:
    """Vendor-facing entry point: 'ODOS, please deliver this one.'

    Creates the delivery, and offers it immediately if the order is already
    packed. If it isn't yet, the offer is created the moment the vendor marks
    it ready -- see offer_ready_order.
    """
    package = package_of(db, order, actor)
    if trips.travels_together(order, package):
        delivery = active_delivery_for_order(db, order.id, store_id=package.store_id)
        if delivery is not None and search_ran_out(db, delivery):
            trips.package_ready(db, order, package, actor=actor)
            return delivery
    refuse_if_odos_collects_it_anyway(order, package)
    delivery = create_delivery_for_package(db, order, package, actor=actor)

    if (
        package.vendor_status in {"ready", "out_for_delivery"}
        and delivery.status == DeliveryStatus.PENDING_ASSIGNMENT.value
        and not waits_for_run(db, delivery)
    ):
        open_offer(db, delivery, actor=actor, actor_type="vendor", force_open_pool=True)

    return delivery


def refuse_if_odos_collects_it_anyway(order: Order, package: OrderPackage) -> None:
    if trips.travels_together(order, package):
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail=(
                "One ODOS rider collects this order from every shop on it. Pack your items and mark "
                "them ready, and the rider comes to you."
            ),
        )


def search_ran_out(db: Session, delivery: Delivery) -> bool:
    """Every rider was asked and none took it. Nothing asks them again on its own."""
    return delivery.status == DeliveryStatus.PENDING_ASSIGNMENT.value and not waits_for_run(db, delivery)


def waits_for_run(db: Session, delivery: Delivery, *, now: datetime | None = None) -> bool:
    """A day delivery is held for that day's runs until they are drawn up."""
    from app.services.day_run_service import lists_closed

    if delivery.service != "day" or delivery.deliver_on is None:
        return False
    zone = trips.zone_of(db, delivery)
    return zone is not None and zone.day_runs_enabled and not lists_closed(db, delivery.deliver_on, now=now)


def offer_ready_order(
    db: Session, order: Order, *, actor: User, package: OrderPackage | None = None
) -> DeliveryOffer | None:
    """Called when a vendor moves their package to `ready`.

    A package that travels with other shops' goes to one ODOS rider for all of
    them (trip_service). On its own, a shop in `own` mode is left to send it out
    itself unless it already asked ODOS; for `odos` and `hybrid` shops this
    creates the delivery (if there isn't a live one) and opens the offer, scoped
    by mode in open_offer.

    Idempotent: a live delivery that is already offered or held is left alone,
    so marking ready twice never produces a second open offer. `package` is for
    ODOS staff, who act on a shop's behalf.
    """
    package = package or package_of(db, order, actor)
    if (
        order.payment_status not in HOLDS_MONEY
        or order.status in {"cancelled", "refunded", "expired", "payment_failed"}
        or order.delivery_method == "collect"
    ):
        # Never fail the vendor's "ready" action over a delivery that
        # cannot exist; the order stays on the shop's own flow.
        return None
    if trips.travels_together(order, package) and settings.courier_dispatch_enabled:
        return trips.package_ready(db, order, package, actor=actor)
    delivery = active_delivery_for_order(db, order.id, store_id=package.store_id)
    if delivery is None:
        store = db.get(Store, package.store_id) if package.store_id else None
        # Once grouped with others and now alone, it was always ODOS's to carry.
        if store_delivery_mode(store) == MODE_OWN and package.trip_group is None:
            return None
        if not settings.courier_dispatch_enabled:
            return None
        delivery = create_delivery_for_package(db, order, package, actor=actor, actor_type="vendor")
    if delivery.status != DeliveryStatus.PENDING_ASSIGNMENT.value or waits_for_run(db, delivery):
        return None
    return open_offer(
        db, delivery, actor=actor, actor_type="vendor", force_open_pool=package.trip_group is not None
    )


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


#: Requests in a row a rider may let ring out before they are taken offline.
MISSED_BEFORE_OFFLINE = 3


def count_missed(db: Session, offer: DeliveryOffer) -> None:
    """The minute is up. Whoever was asked and said nothing missed it, once per
    request; three in a row and their phone is probably in a pocket."""
    if offer.invited_courier_ids is None or offer.vendor_id is not None:
        return
    from app.services.delivery_notifications import notify_user
    from app.services.rider_matching import busy_couriers, who_said_no

    delivery = db.get(Delivery, offer.delivery_id)
    if delivery is None:
        return
    said_no, busy = who_said_no(db, delivery), set(db.scalars(busy_couriers(db)))
    for courier_id in offer.invited_courier_ids:
        courier = db.get(Courier, uuid.UUID(courier_id))
        if (
            courier is None or not courier.is_online or courier.user_id in said_no or courier.id in busy
            or courier_id in offer.missed_courier_ids or _asked_before(db, courier, offer)
        ):
            continue
        offer.missed_courier_ids = [*offer.missed_courier_ids, courier_id]
        courier.missed_offers = (courier.missed_offers or 0) + 1
        if courier.missed_offers < MISSED_BEFORE_OFFLINE:
            continue
        courier.is_online, courier.missed_offers = False, 0
        notify_user(
            db, courier.user, kind="courier_offline", title="You're offline now",
            body="Three requests went by without an answer, so we've stopped sending them. Tap to go back online.",
            accent="neutral", action_label="Go online", route_type="courier_home", route_target_id=str(courier.id),
        )


def _asked_before(db: Session, courier: Courier, offer: DeliveryOffer) -> bool:
    """An older request was on their screen, so they never saw this one. One
    they already let pass is no longer in the way."""
    return bool(
        db.scalar(
            select(DeliveryOffer.id).where(
                DeliveryOffer.status == "open", DeliveryOffer.id != offer.id, DeliveryOffer.vendor_id.is_(None),
                DeliveryOffer.created_at < offer.created_at,
                DeliveryOffer.invited_courier_ids.contains([str(courier.id)]),
                ~DeliveryOffer.missed_courier_ids.contains([str(courier.id)]),
            ).limit(1)
        )
    )


def give_rider_time_for_the_next(db: Session, courier: Courier) -> None:
    """They just answered one request. If another was waiting behind it, its
    minute starts now rather than when it was sent."""
    from app.services.delivery_realtime import queue_offered
    from app.services.rider_matching import who_said_no

    now = datetime.now(UTC)
    asked = db.scalars(
        select(DeliveryOffer).where(
            DeliveryOffer.status == "open", DeliveryOffer.vendor_id.is_(None),
            DeliveryOffer.invited_courier_ids.contains([str(courier.id)]),
            ~DeliveryOffer.missed_courier_ids.contains([str(courier.id)]),
        ).order_by(DeliveryOffer.created_at)
    ).all()
    # Not the one they just turned down: it stays open for the others.
    following = next(
        (o for o in asked if courier.user_id not in who_said_no(db, db.get(Delivery, o.delivery_id))), None
    )
    waiting = following and db.scalar(
        select(DeliveryOffer).where(DeliveryOffer.id == following.id, DeliveryOffer.status == "open")
        .with_for_update(skip_locked=True)
    )
    if waiting is not None and now < _search_ends(db, waiting):
        waiting.sla_deadline = now + timedelta(seconds=OFFER_SECONDS)
        queue_offered(db, waiting, again=True)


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
        count_missed(db, offer)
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
            for each in trips.job_of(db, delivery):
                if each.status == DeliveryStatus.OFFERED.value:
                    apply_transition(
                        db,
                        each,
                        "expire_offer",
                        actor_type="system",
                        context={"offer_id": str(offer.id)},
                    )
            if offer.vendor_id is not None:
                # A vendor's own riders had first refusal and didn't take it.
                # Escalate to the open pool instead of leaving it to stall --
                # an order must not sit unclaimed. Flushed first, or the new
                # offer would find this one still open and close it.
                db.flush()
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
