"""Who should be asked to carry a delivery, best first.

A rider is ranked by how many minutes they need to reach the shop: distance over
what their vehicle really does, not distance alone, so someone on a motorbike
2 km away comes before someone on foot 1 km away. Small adjustments follow:

* an old position is less trustworthy, so it costs a few minutes;
* a rider who keeps turning work down lately is asked a little later;
* one who has waited longest is asked a little sooner, so the same few riders
  nearest a busy shop don't get everything.

Automatic offers go out in rounds. The nearest few are asked first, then a wider
circle, then every rider who may take it, including those whose position we
don't have. Nobody is left out for good, and a round that would add nobody is
skipped, so a quiet area loses no time.

Positions are used here and never shown: a shop sees minutes, not a map.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import ACTIVE_STATUSES, Courier, Delivery, DeliveryEvent, DeliveryOffer, Order, Store, User
from app.models.courier import COURIER_ACTIVE
from app.services.delivery_zone_service import ROAD_FACTOR, haversine_km
from app.services.trip_service import has_large_item, helping_or_stuck, in_a_breakdown, job_of, jobs_held, trip_of

#: (how many riders at most, within how many km of the shop by road). After the
#: last one everyone in scope is asked.
ROUNDS: tuple[tuple[int, float], ...] = ((3, 3.0), (10, 7.0))

#: What each vehicle does in town, km/h, stops and traffic included.
SPEED_KMH = {"on_foot": 4.5, "bike": 12.0, "motorbike": 25.0, "car": 20.0, "van": 18.0}
#: The longest trip, shop to customer, each is sensible for. The rest have none.
LONGEST_TRIP_KM = {"on_foot": 2.5, "bike": 8.0}

#: Older than this, a position says nothing about where they are now.
POSITION_USABLE = timedelta(minutes=30)
POSITION_FRESH = timedelta(minutes=5)
STALE_MINUTES = 4.0
DECLINE_MINUTES = 3.0
DECLINE_MINUTES_MAX = 9.0
DECLINES_COUNT_FOR = timedelta(hours=2)
WAITING_MINUTES_MAX = 5.0


@dataclass(frozen=True)
class Candidate:
    courier: Courier
    user: User
    #: Road distance to the shop, and the time it takes. None without a usable position.
    distance_km: float | None
    minutes: int | None
    #: Their vehicle suits the length of this trip.
    suited: bool
    #: Turned this delivery down, or handed it back.
    declined: bool
    score: float


def vehicle_name(courier: Courier) -> str:
    return getattr(courier.vehicle_type, "value", courier.vehicle_type)


def who_said_no(db: Session, delivery: Delivery) -> set[uuid.UUID]:
    """User ids of riders who turned this delivery down in the current round of
    asking, or gave it back at any time."""
    offer_id = db.scalar(
        select(DeliveryOffer.id)
        .where(DeliveryOffer.delivery_id == delivery.id, DeliveryOffer.status == "open")
        .limit(1)
    )
    said_no = set()
    for user_id, context in db.execute(
        select(DeliveryEvent.actor_user_id, DeliveryEvent.context).where(
            DeliveryEvent.delivery_id == delivery.id, DeliveryEvent.event == "offer_declined"
        )
    ).all():
        context = context or {}
        if context.get("reason") == "handed_back" or context.get("offer_id") == str(offer_id):
            said_no.add(user_id)
    return said_no


def own_interest(db: Session, delivery: Delivery) -> set[uuid.UUID]:
    """The shopper and the shop's owner. Neither may carry this for ODOS: they
    would hold both sides of the code that proves it arrived."""
    ids = set()
    order = delivery.order or db.get(Order, delivery.order_id)
    if order is not None and order.user_id:
        ids.add(order.user_id)
    store = db.get(Store, delivery.vendor_id) if delivery.vendor_id else None
    if store is not None and store.vendor_user_id:
        ids.add(store.vendor_user_id)
    return ids


def busy_couriers(db: Session):
    """Ids of couriers already holding as much as they may, or busy with a
    breakdown. Three packages on one trip are one job."""
    return (
        select(Delivery.courier_id)
        .where(Delivery.courier_id.is_not(None), Delivery.status.in_(ACTIVE_STATUSES))
        .group_by(Delivery.courier_id)
        .having(
            func.count(func.distinct(func.coalesce(Delivery.trip_id, Delivery.id)))
            >= max(int(settings.courier_max_active_deliveries or 1), 1)
        )
        .union(in_a_breakdown())
    )


#: Handing over in moments: near the customer, with nothing else on board.
NEARLY_DONE_KM = 2.0
HANDOVER_MINUTES = 4.0


def nearly_done(db: Session, courier: Courier) -> tuple[float, float] | None:
    """The door a rider is about to finish at, when their next job may already
    be lined up: one ODOS job, everything on board going there now."""
    held = db.scalars(
        select(Delivery).where(Delivery.courier_id == courier.id, Delivery.status.in_(ACTIVE_STATUSES))
    ).all()
    if courier.vendor_id is not None or helping_or_stuck(db, courier.id) or not held or len({d.order_id for d in held}) != 1:
        return None
    if any(d.status not in ("en_route_to_customer", "arrived_at_customer", "delivery_verification") for d in held):
        return None
    door = (held[0].dropoff_latitude, held[0].dropoff_longitude)
    here = (courier.current_latitude, courier.current_longitude)
    if None in (*door, *here) or haversine_km(*here, *door) * float(ROAD_FACTOR) > NEARLY_DONE_KM:
        return None
    return door


def may_take_another(db: Session, courier: Courier) -> bool:
    if helping_or_stuck(db, courier.id):
        return False
    held = jobs_held(db, courier.id)
    allowed = max(int(settings.courier_max_active_deliveries or 1), 1)
    return held < allowed or (held == allowed and nearly_done(db, courier) is not None)


def asked_elsewhere(db: Session, delivery: Delivery, now: datetime) -> set[str]:
    """Riders with another request on their screen. They are asked one thing at
    a time, so this one goes to the next nearest."""
    asked: set[str] = set()
    for offer in db.scalars(
        select(DeliveryOffer).where(
            DeliveryOffer.status == "open", DeliveryOffer.delivery_id != delivery.id,
            DeliveryOffer.invited_courier_ids.is_not(None), DeliveryOffer.sla_deadline > now,
        )
    ):
        said_no = who_said_no(db, db.get(Delivery, offer.delivery_id))
        for courier_id in set(offer.invited_courier_ids) - set(offer.missed_courier_ids):
            courier = db.get(Courier, uuid.UUID(courier_id))
            if courier is not None and courier.user_id not in said_no:
                asked.add(courier_id)
    return asked


def candidates(
    db: Session, delivery: Delivery, *, vendor_scope: str | None = None, now: datetime | None = None
) -> list[Candidate]:
    """Riders who could take this now, best first: online, active, free and in
    scope (the shop's own riders with `vendor_scope`, ODOS riders without).
    Those who already said no come last, marked."""
    now = now or datetime.now(UTC)
    rows = db.execute(
        select(Courier, User)
        .join(User, User.id == Courier.user_id)
        .where(
            Courier.is_online.is_(True),
            Courier.status == COURIER_ACTIVE,
            User.is_active.is_(True),
            Courier.vendor_id == vendor_scope if vendor_scope else Courier.vendor_id.is_(None),
        )
    ).all()
    busy = set(db.scalars(busy_couriers(db)))
    finishing = {
        courier.id: door for courier, _ in rows if courier.id in busy and (door := nearly_done(db, courier))
    }
    rows = [(courier, user) for courier, user in rows if courier.id not in busy or courier.id in finishing]
    job = job_of(db, delivery) if delivery.trip_id else [delivery]
    excluded = set().union(*(own_interest(db, d) for d in job)) if vendor_scope is None else set()
    needs_car = any(has_large_item(db, d) for d in job)
    rows = [(courier, user) for courier, user in rows if user.id not in excluded]
    if not rows:
        return []

    said_no = who_said_no(db, delivery)
    declines = Counter(
        db.scalars(
            select(DeliveryEvent.actor_user_id).where(
                DeliveryEvent.event == "offer_declined",
                DeliveryEvent.actor_user_id.in_([user.id for _, user in rows]),
                DeliveryEvent.occurred_at >= now - DECLINES_COUNT_FOR,
            )
        )
    )
    last_run = dict(
        db.execute(
            select(Delivery.courier_id, func.max(Delivery.updated_at))
            .where(Delivery.courier_id.in_([courier.id for courier, _ in rows]))
            .group_by(Delivery.courier_id)
        ).all()
    )
    trip = trip_of(db, delivery)
    length = (trip or delivery).distance_km
    trip_km = float(length) if length is not None else None
    door = (delivery.dropoff_latitude, delivery.dropoff_longitude)

    found = []
    for courier, user in rows:
        distance = _distance_to_shop(courier, delivery, now, leaving_from=finishing.get(courier.id))
        vehicle = vehicle_name(courier)
        minutes = None if distance is None else distance / SPEED_KMH.get(vehicle, 20.0) * 60
        if minutes is not None and courier.id in finishing:
            minutes += HANDOVER_MINUTES
        # Without a position there is no telling, so after everyone we can place.
        score = 1000.0 if minutes is None else minutes
        if minutes is not None and now - courier.location_updated_at > POSITION_FRESH:
            score += STALE_MINUTES
        score += min(declines[user.id] * DECLINE_MINUTES, DECLINE_MINUTES_MAX)
        ended = last_run.get(courier.id)
        waited = WAITING_MINUTES_MAX if ended is None else (now - ended).total_seconds() / 600
        score -= min(max(waited, 0), WAITING_MINUTES_MAX)
        score -= _on_the_way_home(courier, delivery, door, now)
        found.append(
            Candidate(
                courier=courier,
                user=user,
                distance_km=None if distance is None else round(distance, 1),
                minutes=None if minutes is None else max(1, round(minutes)),
                suited=(trip_km is None or trip_km <= LONGEST_TRIP_KM.get(vehicle, float("inf")))
                and (not needs_car or vehicle in ("car", "van")),
                declined=user.id in said_no,
                score=score,
            )
        )
    found.sort(key=lambda c: (c.declined, not c.suited, c.score, str(c.courier.id)))
    return found


#: What heading home is worth, in minutes, when a job ends that much nearer to it.
HOMEWARD_MINUTES = 8.0


def _on_the_way_home(courier: Courier, delivery: Delivery, door: tuple, now: datetime) -> float:
    home = (courier.heading_latitude, courier.heading_longitude)
    shop = (delivery.pickup_latitude, delivery.pickup_longitude)
    if courier.heading_until is None or courier.heading_until < now or None in (*home, *door, *shop):
        return 0.0
    before, after = haversine_km(*shop, *home), haversine_km(*door, *home)
    if before <= 0:
        return -HOMEWARD_MINUTES
    return HOMEWARD_MINUTES * max(-1.0, min(1.0, (before - after) / before))


def _distance_to_shop(
    courier: Courier, delivery: Delivery, now: datetime, *, leaving_from: tuple[float, float] | None = None
) -> float | None:
    if None in (
        courier.current_latitude, courier.current_longitude, courier.location_updated_at,
        delivery.pickup_latitude, delivery.pickup_longitude,
    ):
        return None
    if now - courier.location_updated_at > POSITION_USABLE:
        return None
    here = leaving_from or (courier.current_latitude, courier.current_longitude)
    return float(ROAD_FACTOR) * haversine_km(*here, delivery.pickup_latitude, delivery.pickup_longitude)


def next_round(
    db: Session, delivery: Delivery, *, after: int = 0, invited: list[str] | None = None,
    now: datetime | None = None,
) -> tuple[int, list[str] | None]:
    """The round to ask next, and everyone it covers (None: everybody in the
    pool). Those already asked stay asked."""
    already = list(invited or [])
    elsewhere = asked_elsewhere(db, delivery, now or datetime.now(UTC))
    pool = [
        c for c in candidates(db, delivery, now=now)
        if c.suited and not c.declined and c.minutes is not None and str(c.courier.id) not in elsewhere
    ]
    for number, (most, within_km) in enumerate(ROUNDS, start=1):
        if number <= after:
            continue
        near = [str(c.courier.id) for c in pool if c.distance_km <= within_km][:most]
        if fresh := [courier_id for courier_id in near if courier_id not in already]:
            return number, already + fresh
    return len(ROUNDS) + 1, None
