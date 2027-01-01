"""Several packages, one rider: keeping a trip and its deliveries in step.

Everything that acts on "the job a rider has" goes through here, and a delivery
without a trip is a job of one, so callers never need to ask which it is.

What a rider does at a stop touches every package it is true for:

* at a shop, all of that shop's packages on the trip (one code for them all);
* at a door, all of that shopper's packages on the trip (one code, one visit).

The order row is locked first, as everywhere in the delivery code. Jobs that
span several orders lock them in id order.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    Courier,
    Delivery,
    DeliveryEvent,
    DeliveryOffer,
    DeliveryStatus,
    DeliveryTrip,
    DeliveryZone,
    Order,
    OrderPackage,
    RiderAlert,
)
from app.models.delivery_trip import TRIP_ACTIVE, TRIP_CANCELLED, TRIP_COMBINED, TRIP_DAY, TRIP_DONE, TRIP_WAITING
from app.services.delivery_zone_service import compute_rider_pay, money, resolve_zone, road_distance_km
from app.services.distance_pricing import LARGE_ITEM_EXTRA, split_evenly
from app.services.order_state_service import HOLDS_MONEY

logger = logging.getLogger(__name__)
S = DeliveryStatus

#: Start looking for a rider this long before the last shop is packed.
LOOK_AHEAD = timedelta(minutes=10)
#: A shop this late no longer holds up the others. Reminded half way there.
SHOP_TOO_LATE = timedelta(minutes=45)
SHOP_REMINDER = timedelta(minutes=20)

BEFORE_PICKUP = frozenset(
    {S.ACCEPTED.value, S.EN_ROUTE_TO_PICKUP.value, S.ARRIVED_AT_PICKUP.value, S.PICKUP_VERIFICATION.value}
)
ON_BOARD = frozenset(
    {
        S.PICKED_UP.value, S.EN_ROUTE_TO_CUSTOMER.value, S.ARRIVED_AT_CUSTOMER.value,
        S.DELIVERY_VERIFICATION.value,
    }
)
GOING_BACK = frozenset({S.DELIVERY_FAILED.value, S.RETURN_REQUIRED.value, S.RETURNING_TO_VENDOR.value})
UNCLAIMED = frozenset({S.PENDING_ASSIGNMENT.value, S.OFFERED.value})


# --------------------------------------------------------------------------
# Who is on the trip
# --------------------------------------------------------------------------


def trip_of(db: Session, delivery: Delivery) -> DeliveryTrip | None:
    return db.get(DeliveryTrip, delivery.trip_id) if delivery.trip_id else None


def members(db: Session, trip: DeliveryTrip) -> list[Delivery]:
    """Everything still on the trip, in the order it is collected."""
    return list(
        db.scalars(
            select(Delivery)
            .where(Delivery.trip_id == trip.id, Delivery.status != S.CANCELLED.value)
            .order_by(Delivery.pickup_stop, Delivery.created_at, Delivery.id)
        )
    )


def job_of(db: Session, delivery: Delivery) -> list[Delivery]:
    """This delivery and those sharing its fate until they are collected: taken,
    handed back or given away together."""
    trip = trip_of(db, delivery)
    return [delivery] if trip is None else members(db, trip) or [delivery]


def same_door(db: Session, delivery: Delivery, statuses=None) -> list[Delivery]:
    """This shopper's packages on the trip, this one first."""
    if delivery.trip_id is None:
        return [delivery]
    others = [
        d for d in members(db, trip_of(db, delivery))
        if d.id != delivery.id and d.order_id == delivery.order_id and (statuses is None or d.status in statuses)
    ]
    return [delivery, *others]


def same_shop(db: Session, delivery: Delivery) -> list[Delivery]:
    """This shop's packages still to collect on the trip, this one first."""
    if delivery.trip_id is None:
        return [delivery]
    others = [
        d for d in members(db, trip_of(db, delivery))
        if d.id != delivery.id and d.vendor_id == delivery.vendor_id and d.status in BEFORE_PICKUP
    ]
    return [delivery, *others]


def lock_job(db: Session, delivery_id: uuid.UUID) -> list[Delivery]:
    """Lock every order on the job (in id order), then its deliveries."""
    from app.services.delivery_lifecycle_service import _lock_order_by_id

    row = db.execute(select(Delivery.trip_id, Delivery.order_id).where(Delivery.id == delivery_id)).first()
    if row is None:
        return []
    same = Delivery.trip_id == row.trip_id if row.trip_id else Delivery.id == delivery_id
    for order_id in sorted(set(db.scalars(select(Delivery.order_id).where(same)))):
        _lock_order_by_id(db, order_id)
    db.scalars(
        select(Delivery).where(same).order_by(Delivery.id).with_for_update().execution_options(populate_existing=True)
    ).all()
    found = db.get(Delivery, delivery_id)
    return [found, *(d for d in job_of(db, found) if d.id != found.id)]


def jobs_held(db: Session, courier_id: uuid.UUID, *, besides: Delivery | None = None) -> int:
    """How many trips a rider has on their hands. Three packages for one door
    are one job."""
    query = select(func.count(func.distinct(func.coalesce(Delivery.trip_id, Delivery.id)))).where(
        Delivery.courier_id == courier_id, Delivery.status.in_(ACTIVE_STATUSES)
    )
    if besides is not None:
        query = query.where(func.coalesce(Delivery.trip_id, Delivery.id) != (besides.trip_id or besides.id))
    return int(db.scalar(query) or 0)


def in_a_breakdown():
    """Ids of riders who are stuck with a dead bike, or riding to one who is.
    Neither can take anything else on."""
    under_way = (RiderAlert.kind == "breakdown", RiderAlert.status == "open")
    return select(RiderAlert.courier_id).where(*under_way).union(
        select(RiderAlert.rescue_courier_id).where(*under_way, RiderAlert.rescue_courier_id.is_not(None))
    )


def helping_or_stuck(db: Session, courier_id: uuid.UUID) -> bool:
    return courier_id in set(db.scalars(in_a_breakdown()))


# --------------------------------------------------------------------------
# The next stop
# --------------------------------------------------------------------------


def next_step(db: Session, courier: Courier) -> Delivery | None:
    """The one delivery the rider should act on now. The job they took first
    comes first; in it, collect everything, then deliver in order, then take
    back what couldn't be delivered."""
    held = db.scalars(
        select(Delivery).where(Delivery.courier_id == courier.id, Delivery.status.in_(ACTIVE_STATUSES))
    ).all()
    if not held:
        return None
    started = {}
    for d in held:
        key = d.trip_id or d.id
        started[key] = min(started.get(key, d.accepted_at or d.created_at), d.accepted_at or d.created_at)
    job = min(started, key=lambda key: (started[key], str(key)))
    return min((d for d in held if (d.trip_id or d.id) == job), key=_urgency)


def _urgency(d: Delivery) -> tuple:
    if d.status in (S.ARRIVED_AT_CUSTOMER.value, S.DELIVERY_VERIFICATION.value, S.EN_ROUTE_TO_CUSTOMER.value):
        phase = 0  # already going to this door
    elif d.status in BEFORE_PICKUP:
        phase = 1
    elif d.status == S.PICKED_UP.value:
        phase = 2
    elif d.status == S.CUSTOMER_UNAVAILABLE.value:
        phase = 3  # tried once: after everyone else
    else:
        phase = 4
    place = d.pickup_stop if phase in (1, 4) else d.dropoff_stop
    return phase, place, d.created_at, str(d.id)


def uncollected(db: Session, delivery: Delivery) -> list[Delivery]:
    """Packages the rider still has to fetch before riding to the customers."""
    if delivery.trip_id is None:
        return []
    return [d for d in members(db, trip_of(db, delivery)) if d.status in BEFORE_PICKUP]


def stops_before(db: Session, delivery: Delivery) -> int | None:
    """For the shopper on a day run: doors still ahead of theirs. None when
    their trip has no other doors."""
    trip = trip_of(db, delivery)
    if trip is None or trip.kind != TRIP_DAY or delivery.status not in (S.PICKED_UP.value, *BEFORE_PICKUP):
        return None
    mine = delivery.dropoff_stop
    return len(
        {
            d.order_id for d in members(db, trip)
            if d.order_id != delivery.order_id and d.dropoff_stop < mine and d.status in (*ON_BOARD, *BEFORE_PICKUP)
        }
    )


# --------------------------------------------------------------------------
# Route and pay
# --------------------------------------------------------------------------


def _leg(a: tuple | None, b: tuple | None) -> Decimal:
    if a is None or b is None:
        return Decimal("0")
    return road_distance_km(*a, *b) or Decimal("0")


def shop_pin(d: Delivery) -> tuple[float, float] | None:
    return None if None in (d.pickup_latitude, d.pickup_longitude) else (d.pickup_latitude, d.pickup_longitude)


def door_pin(d: Delivery) -> tuple[float, float] | None:
    return None if None in (d.dropoff_latitude, d.dropoff_longitude) else (d.dropoff_latitude, d.dropoff_longitude)


def _shortest_collection(deliveries: list[Delivery]) -> list[Delivery]:
    """At most three shops, so every order of visiting them is tried."""
    from itertools import permutations

    door = next((door_pin(d) for d in deliveries if door_pin(d)), None)

    def length(route) -> Decimal:
        pins = [shop_pin(d) for d in route] + [door]
        return sum((_leg(a, b) for a, b in zip(pins, pins[1:], strict=False)), Decimal("0"))

    return list(min(permutations(deliveries), key=length))


def price_combined(db: Session, trip: DeliveryTrip) -> None:
    """Order the shops, measure the route and share the pay out over the
    packages. Never called once a rider has agreed to a price."""
    route = _shortest_collection(members(db, trip))
    if not route:
        return
    for place, d in enumerate(route):
        d.pickup_stop, d.dropoff_stop = place, 0
    pins = [shop_pin(d) for d in route] + [next((door_pin(d) for d in route if door_pin(d)), None)]
    known = None not in pins
    km = sum((_leg(a, b) for a, b in zip(pins, pins[1:], strict=False)), Decimal("0"))
    zone = resolve_zone(db, *(pins[0] or (None, None)))
    quote = compute_rider_pay(zone, km if known else None)
    trip.zone_id = zone.id if zone else None
    trip.distance_km = float(km) if known else None
    if quote.amount is None:
        trip.rider_pay_amount = trip.rider_pay_breakdown = None
    else:
        extra = money(zone.extra_shop_pay) * (len(route) - 1)
        large = money(LARGE_ITEM_EXTRA) if any(has_large_item(db, d) for d in route) else money(0)
        trip.rider_pay_amount = float(quote.amount + extra + large)
        trip.rider_pay_breakdown = {
            **quote.breakdown, "extra_shops": float(extra), "large_item": float(large),
            "total": trip.rider_pay_amount, "stops": len(route) + 1,
        }
    share_pay(trip, route)


def share_pay(trip: DeliveryTrip, deliveries: list[Delivery]) -> None:
    """Each package carries its part of the trip's pay, so the wallet, failed
    trips and reports keep working per delivery."""
    shares = [None] * len(deliveries)
    if trip.rider_pay_amount is not None and deliveries:
        shares = split_evenly(trip.rider_pay_amount, len(deliveries))
    for d, share in zip(deliveries, shares, strict=True):
        d.rider_pay_amount = share
        d.zone_id = trip.zone_id
        d.rider_pay_breakdown = (
            None if share is None else {
                "trip_total": trip.rider_pay_amount, "packages": len(deliveries), "total": share,
                "bonus": round(float((trip.rider_pay_breakdown or {}).get("bonus") or 0) / len(deliveries), 2),
            }
        )


def has_large_item(db: Session, delivery: Delivery) -> bool:
    return "large" in item_sizes(db, delivery)


def item_sizes(db: Session, delivery: Delivery) -> set[str]:
    from app.models import OrderItem, Product

    query = (
        select(Product.package_size).join(OrderItem, OrderItem.product_id == Product.id)
        .where(OrderItem.order_id == delivery.order_id)
    )
    if delivery.vendor_id:
        query = query.where(OrderItem.store_id == delivery.vendor_id)
    return set(db.scalars(query))


# --------------------------------------------------------------------------
# Orders from several shops
# --------------------------------------------------------------------------


def group_of(order: Order, package: OrderPackage) -> list[OrderPackage]:
    """The packages meant to travel with this one, itself included."""
    if package.trip_group is None:
        return [package]
    return [p for p in order.packages if p.trip_group == package.trip_group and p.vendor_status != "cancelled"]


def on_its_own(order: Order, package: OrderPackage) -> None:
    """It no longer travels with the others: it gets its own rider and its own visit."""
    if travels_together(order, package):
        package.trip_group = max(p.trip_group or 0 for p in order.packages) + 1


def travels_together(order: Order, package: OrderPackage) -> bool:
    return len(group_of(order, package)) > 1


def _still_at_shop(package: OrderPackage) -> bool:
    return package.delivery_status in ("not_dispatched", "rescheduled")


def _nearly_ready(package: OrderPackage, now: datetime) -> bool:
    return package.vendor_status == "ready" or (package.ready_by is not None and package.ready_by <= now + LOOK_AHEAD)


def package_ready(db: Session, order: Order, package: OrderPackage, *, actor, now: datetime | None = None):
    """A shop on a combined order has packed its part. Look for the rider once
    the others are packed too, or nearly. Returns the offer, if one opened."""
    now = now or datetime.now(UTC)
    group = [p for p in group_of(order, package) if _still_at_shop(p)]
    if not all(_nearly_ready(p, now) for p in group):
        return None
    return send_together(db, order, group, actor=actor)


def offer_when_all_nearly_ready(db: Session, order: Order, package: OrderPackage) -> None:
    if order.payment_status not in HOLDS_MONEY or not settings.courier_dispatch_enabled or order.delivery_method == "collect":
        return
    if travels_together(order, package) and live_delivery(db, order, package) is None:
        package_ready(db, order, package, actor=None)


def offer_ahead(db: Session, now: datetime) -> None:
    """Combined orders whose shops all said they'd be packed about now."""
    for order in db.scalars(
        select(Order).where(
            Order.payment_status.in_(HOLDS_MONEY), Order.status == "processing",
            Order.id.in_(
                select(OrderPackage.order_id).where(
                    OrderPackage.trip_group.is_not(None), OrderPackage.ready_by <= now + LOOK_AHEAD,
                    OrderPackage.vendor_status.in_(("confirmed", "processing")),
                    OrderPackage.delivery_status == "not_dispatched",
                )
            ),
        ).with_for_update(skip_locked=True)
    ).all():
        for package in {p.trip_group: p for p in order.packages if p.trip_group is not None}.values():
            offer_when_all_nearly_ready(db, order, package)
    db.commit()


def send_together(db: Session, order: Order, packages: list[OrderPackage], *, actor=None):
    """One trip for these packages, put to ODOS riders."""
    from app.services.delivery_dispatch_service import create_delivery_for_package, open_offer, waits_for_run

    actor_type = "vendor" if actor is not None else "system"
    deliveries = [create_delivery_for_package(db, order, p, actor=actor, actor_type=actor_type) for p in packages]
    waiting = [d for d in deliveries if d.status == S.PENDING_ASSIGNMENT.value]
    if not waiting:
        return None
    if len(waiting) == 1:
        if waits_for_run(db, waiting[0]):
            return None
        return open_offer(db, waiting[0], actor=actor, actor_type=actor_type, force_open_pool=True)
    trip = next((t for d in waiting if (t := trip_of(db, d)) and t.status == TRIP_WAITING), None)
    if trip is None:
        trip = DeliveryTrip(kind=TRIP_COMBINED, order_id=order.id, status=TRIP_WAITING)
        db.add(trip)
        db.flush()
    for d in waiting:
        d.trip_id = trip.id
    db.flush()
    price_combined(db, trip)
    db.flush()
    if waits_for_run(db, waiting[0]):
        return None
    return open_offer(db, members(db, trip)[0], actor=actor, actor_type=actor_type, force_open_pool=True)


def chase_late_shops(db: Session, now: datetime) -> None:
    """Shops holding up a combined order: remind them, then send the rest."""
    from app.services.delivery_notifications import notify_user
    from app.services.order_package_service import NOT_DISPATCHED

    waiting = db.scalars(
        select(Order).where(
            Order.payment_status.in_(HOLDS_MONEY),
            Order.status.not_in(("cancelled", "refunded", "expired", "delivered", "completed")),
            Order.id.in_(
                select(OrderPackage.order_id).where(
                    OrderPackage.trip_group.is_not(None), OrderPackage.vendor_status == "ready",
                    OrderPackage.delivery_status == NOT_DISPATCHED, OrderPackage.ready_at < now - SHOP_REMINDER,
                )
            ),
        )
    ).all()
    for order in waiting:
        for number in {p.trip_group for p in order.packages if p.trip_group is not None}:
            group = [p for p in order.packages if p.trip_group == number and p.vendor_status != "cancelled"]
            packed = [p for p in group if p.vendor_status == "ready" and _still_at_shop(p)]
            late = [p for p in group if p.vendor_status not in ("ready", "out_for_delivery", "delivered")]
            if not packed or not late or any(live_delivery(db, order, p) for p in packed):
                continue
            waited = now - min(p.ready_at or now for p in packed)
            if waited >= SHOP_TOO_LATE:
                for p in late:
                    on_its_own(order, p)
                send_together(db, order, packed)
                _tell_split(db, order, late)
                continue
            for p in late:
                if p.late_reminded_at is None and p.vendor_user_id:
                    p.late_reminded_at = now
                    notify_user(
                        db, _user(db, p.vendor_user_id), kind="vendor_order_update",
                        title="The other shops are ready",
                        body=f"Order #{order.order_number} is waiting for your items. Pack them and mark them ready.",
                        accent="warning", action_label="View order", route_type="vendor_order",
                        route_target_id=str(order.id),
                    )
        db.commit()


def _tell_split(db: Session, order: Order, late: list[OrderPackage]) -> None:
    from app.services.delivery_notifications import notify_user

    names = " and ".join(p.store_name or "one shop" for p in late)
    notify_user(
        db, order.user, kind="order_status_update", title="Your order is coming in two parts",
        body=(
            f"{names} needs more time, so the rest of order #{order.order_number} is on its way first. "
            "You don't pay anything extra."
        ),
        accent="neutral", action_label="Track order", route_type="order", route_target_id=str(order.id),
    )


def _user(db: Session, user_id):
    from app.models import User

    return db.get(User, user_id)


def live_delivery(db: Session, order: Order, package: OrderPackage) -> Delivery | None:
    from app.services.delivery_dispatch_service import active_delivery_for_order

    return active_delivery_for_order(db, order.id, store_id=package.store_id)


# --------------------------------------------------------------------------
# Changes along the way
# --------------------------------------------------------------------------


def taken(db: Session, delivery: Delivery, courier: Courier) -> None:
    trip = trip_of(db, delivery)
    if trip is not None:
        trip.status, trip.courier_id = TRIP_ACTIVE, courier.id
        trip.accepted_at = datetime.now(UTC)


def let_go(db: Session, delivery: Delivery) -> None:
    """Nobody has the trip any more, so its price may be worked out again."""
    trip = trip_of(db, delivery)
    if trip is not None and trip.status == TRIP_ACTIVE:
        trip.status, trip.courier_id, trip.accepted_at = TRIP_WAITING, None, None


def leave_trip(db: Session, delivery: Delivery) -> None:
    """A package came off a trip: cancelled, sent by the shop, or left behind.

    Before a rider agrees, the trip is priced again without it. After, the rider
    keeps what they were promised: its share moves to the packages that remain.
    """
    trip = trip_of(db, delivery)
    if trip is None:
        return
    share = float(delivery.rider_pay_amount or 0)
    rest = [d for d in members(db, trip) if d.id != delivery.id]
    delivery.trip_id = None
    db.flush()
    unpaid = [d for d in rest if d.status not in TERMINAL_STATUSES]
    if trip.courier_id is not None and trip.status == TRIP_ACTIVE:
        if share and unpaid:
            for d, extra in zip(unpaid, split_evenly(share, len(unpaid)), strict=True):
                d.rider_pay_amount = round(float(d.rider_pay_amount or 0) + extra, 2)
                d.rider_pay_breakdown = {
                    **(d.rider_pay_breakdown or {}), "packages": len(unpaid), "total": d.rider_pay_amount
                }
    elif trip.kind == TRIP_COMBINED and rest:
        price_combined(db, trip)
    close_if_over(db, trip)
    db.flush()


def close_if_over(db: Session, trip: DeliveryTrip) -> None:
    db.flush()
    left = members(db, trip)
    if any(d.status not in TERMINAL_STATUSES for d in left):
        return
    trip.status = TRIP_DONE if left else TRIP_CANCELLED
    trip.finished_at = trip.finished_at or datetime.now(UTC)


def reoffer_rest(db: Session, trip_id: uuid.UUID | None) -> None:
    """The package the offer hung on was called off: put up the others."""
    from app.services.delivery_dispatch_service import open_offer

    trip = db.get(DeliveryTrip, trip_id) if trip_id else None
    if trip is None or trip.kind != TRIP_COMBINED or trip.courier_id is not None:
        return
    left = [d for d in members(db, trip) if d.status in UNCLAIMED]
    already = left and db.scalar(
        select(DeliveryOffer.id).where(
            DeliveryOffer.delivery_id.in_([d.id for d in left]), DeliveryOffer.status == "open"
        ).limit(1)
    )
    if left and not already:
        open_offer(db, left[0], actor_type="system", force_open_pool=True)


def record(db: Session, delivery: Delivery, event: str, *, actor_type: str, actor_user_id=None, **context) -> None:
    db.add(
        DeliveryEvent(
            delivery_id=delivery.id, event=event, from_status=delivery.status, to_status=delivery.status,
            actor_type=actor_type, actor_user_id=actor_user_id, context=context or None,
        )
    )


def zone_of(db: Session, delivery: Delivery) -> DeliveryZone | None:
    return db.get(DeliveryZone, delivery.zone_id) if delivery.zone_id else None
