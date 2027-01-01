"""My day: one rider, one area, a whole day's deliveries.

The evening before (or that morning) a rider books an area. At the cut-off the
list closes: every packed day delivery in that area is drawn into runs, each a
sensible loop, and put to the riders who booked. They see all of it, pay
included, and say yes or no. Then they collect everything, and deliver door
after door.

Fewer orders than the area's minimum and no run opens: those go out one by one,
like fast deliveries, and the riders who booked are told straight away.
"""

from __future__ import annotations

import logging
import math
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    ACTIVE_STATUSES,
    Courier,
    DayBooking,
    Delivery,
    DeliveryStatus,
    DeliveryTrip,
    DeliveryZone,
    Order,
    OrderPackage,
    User,
)
from app.models.courier import COURIER_ACTIVE
from app.models.delivery_trip import (
    BOOKED,
    BOOKING_CANCELLED,
    BOOKING_NO_RUN,
    BOOKING_RUNNING,
    TRIP_ACTIVE,
    TRIP_CANCELLED,
    TRIP_DAY,
    TRIP_OFFERED,
)
from app.services import trip_service as trips
from app.services.courier_wallet_service import cash_out_for_the_day
from app.services.delivery_service import ACCRA_TZ, get_delivery_settings_row
from app.services.delivery_zone_service import money
from app.services.order_state_service import HOLDS_MONEY
from app.services.package_handover_service import remind_uncollected

logger = logging.getLogger(__name__)
S = DeliveryStatus

#: Doors one rider can manage in an afternoon.
MOST_DOORS = 14
#: How long a rider has to look at a run before it goes to the next one.
MINUTES_TO_ANSWER = 15
BOOKABLE_DAYS = 7
#: Goods one rider may hold at once, growing as they prove themselves.
LEVELS = (
    # name, deliveries, rating, goods value in GH₵
    ("star", 200, 4.7, 10_000.0),
    ("trusted", 30, 4.3, 6_000.0),
    ("new", 0, 0.0, 3_000.0),
)


def level_of(courier: Courier) -> tuple[str, float]:
    """(level, the most in goods they may carry). A rider nobody has rated yet
    isn't held back for it."""
    done, rating = courier.total_deliveries or 0, courier.rating if courier.rating is not None else 5.0
    return next((name, most) for name, need, stars, most in LEVELS if done >= need and rating >= stars)


def next_level(courier: Courier) -> tuple[str, int] | None:
    """(the level after this one, deliveries still to go)."""
    names = [name for name, *_ in LEVELS]
    at = names.index(level_of(courier)[0])
    if at == 0:
        return None
    name, need, *_ = LEVELS[at - 1]
    return name, max(0, need - (courier.total_deliveries or 0))


def closes_at(db: Session, day: date) -> datetime:
    return datetime.combine(day, time(int(get_delivery_settings_row(db).day_cutoff_hour)), tzinfo=ACCRA_TZ)


def lists_closed(db: Session, day: date, *, now: datetime | None = None) -> bool:
    return (now or datetime.now(UTC)) >= closes_at(db, day)


# --------------------------------------------------------------------------
# Booking a day
# --------------------------------------------------------------------------


def _require_odos_rider(courier: Courier) -> None:
    if courier.vendor_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="You ride for a shop, so the shop plans your day."
        )
    if courier.status != COURIER_ACTIVE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Your rider account is suspended.")


def days_open(db: Session, courier: Courier, *, now: datetime | None = None) -> dict:
    """What a rider can book, and what they already have."""
    now = (now or datetime.now(UTC)).astimezone(ACCRA_TZ)
    zones = db.scalars(
        select(DeliveryZone)
        .where(DeliveryZone.is_active.is_(True), DeliveryZone.day_runs_enabled.is_(True))
        .order_by(DeliveryZone.name)
    ).all()
    days = [now.date() + timedelta(days=n) for n in range(BOOKABLE_DAYS + 1)]
    days = [d for d in days if d.weekday() != 6 and not lists_closed(db, d, now=now)][:BOOKABLE_DAYS]
    waiting = dict(
        db.execute(
            select(func.concat(Delivery.zone_id, "|", Delivery.deliver_on), func.count(func.distinct(Delivery.order_id)))
            .where(
                Delivery.service == "day", Delivery.status == S.PENDING_ASSIGNMENT.value,
                Delivery.deliver_on.in_(days),
            )
            .group_by(Delivery.zone_id, Delivery.deliver_on)
        ).all()
    )
    mine = db.scalars(
        select(DayBooking).where(
            DayBooking.courier_id == courier.id, DayBooking.run_date >= now.date(),
            DayBooking.status != BOOKING_CANCELLED,
        ).order_by(DayBooking.run_date)
    ).all()
    return {
        "closes_at_hour": closes_at(db, now.date()).hour,
        "days": [
            {
                "date": day,
                "areas": [
                    {
                        "zone_id": z.id, "name": z.name, "city": z.city, "at_least": float(z.day_min_pay),
                        "min_orders": z.day_min_orders, "orders_so_far": waiting.get(f"{z.id}|{day}", 0),
                    }
                    for z in zones
                ],
            }
            for day in days
        ],
        "bookings": [_booking(db, b) for b in mine],
    }


def _booking(db: Session, booking: DayBooking) -> dict:
    zone = db.get(DeliveryZone, booking.zone_id)
    trip = db.get(DeliveryTrip, booking.trip_id) if booking.trip_id else None
    return {
        "finished": trip is not None and trip.status == "done",
        "id": booking.id, "date": booking.run_date, "area": zone.name if zone else "", "status": booking.status,
        "at_least": float(zone.day_min_pay) if zone else 0.0, "trip_id": booking.trip_id,
    }


def book_day(db: Session, courier: Courier, zone_id: uuid.UUID, day: date, *, now: datetime | None = None) -> dict:
    _require_odos_rider(courier)
    now = (now or datetime.now(UTC)).astimezone(ACCRA_TZ)
    zone = db.get(DeliveryZone, zone_id)
    if zone is None or not zone.is_active or not zone.day_runs_enabled:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That area isn't open for booking.")
    if day.weekday() == 6 or lists_closed(db, day, now=now) or day > now.date() + timedelta(days=BOOKABLE_DAYS):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="That day can't be booked any more.")
    # Two taps at once wait for each other here.
    db.execute(select(Courier.id).where(Courier.id == courier.id).with_for_update())
    booking = db.scalar(
        select(DayBooking).where(
            DayBooking.courier_id == courier.id, DayBooking.run_date == day, DayBooking.status != BOOKING_CANCELLED
        )
    )
    if booking is None:
        booking = DayBooking(courier_id=courier.id, zone_id=zone.id, run_date=day)
        db.add(booking)
    booking.zone_id = zone.id
    db.commit()
    return _booking(db, booking)


def cancel_booking(db: Session, courier: Courier, booking_id: uuid.UUID) -> None:
    booking = db.scalar(
        select(DayBooking)
        .where(DayBooking.id == booking_id, DayBooking.courier_id == courier.id).with_for_update()
    )
    if booking is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found.")
    if booking.status == BOOKING_RUNNING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Your run is ready. Accept or decline it instead."
        )
    booking.status = BOOKING_CANCELLED
    db.commit()


# --------------------------------------------------------------------------
# Drawing up the runs
# --------------------------------------------------------------------------


class _Door:
    """One shopper's packages: they travel together or not at all."""

    def __init__(self, deliveries: list[Delivery], value: float):
        self.deliveries, self.value = deliveries, value
        self.pin = next((p for d in deliveries if (p := trips.door_pin(d))), None)


def build_runs(db: Session, *, now: datetime | None = None) -> int:
    """At the cut-off, once per area. Returns how many runs were put to riders."""
    now = now or datetime.now(UTC)
    today = now.astimezone(ACCRA_TZ).date()
    if not lists_closed(db, today, now=now):
        return 0
    built = 0
    zone_ids = db.scalars(
        select(Delivery.zone_id).distinct().where(
            Delivery.service == "day", Delivery.status == S.PENDING_ASSIGNMENT.value,
            Delivery.deliver_on <= today, Delivery.zone_id.is_not(None),
        )
    ).all()
    booked = db.scalars(
        select(DayBooking.zone_id).distinct().where(DayBooking.run_date == today, DayBooking.status == BOOKED)
    ).all()
    for zone_id in sorted({*zone_ids, *booked}):
        # Two servers at the cut-off: one draws up the area, the other finds it done.
        zone = db.scalar(select(DeliveryZone).where(DeliveryZone.id == zone_id).with_for_update())
        built += _build_area(db, zone, today, now)
        db.commit()
    return built


def _riders_for(db: Session, zone: DeliveryZone, today: date) -> list[tuple[DayBooking, Courier]]:
    rows = db.execute(
        select(DayBooking, Courier)
        .join(Courier, Courier.id == DayBooking.courier_id)
        .join(User, User.id == Courier.user_id)
        .where(
            DayBooking.zone_id == zone.id, DayBooking.run_date == today, DayBooking.status == BOOKED,
            Courier.status == COURIER_ACTIVE, Courier.vendor_id.is_(None), User.is_active.is_(True),
            Courier.id.not_in(
                select(Delivery.courier_id).where(
                    Delivery.courier_id.is_not(None), Delivery.status.in_(ACTIVE_STATUSES)
                )
            ),
            Courier.id.not_in(trips.in_a_breakdown()),
        )
        .with_for_update(of=DayBooking, skip_locked=True)
    ).all()
    rank = {name: i for i, (name, *_) in enumerate(LEVELS)}
    return sorted(((b, c) for b, c in rows), key=lambda r: (rank[level_of(r[1])[0]], r[0].created_at))


def _doors_waiting(db: Session, zone: DeliveryZone, today: date) -> list[_Door]:
    on_a_run = select(DeliveryTrip.id).where(
        DeliveryTrip.kind == TRIP_DAY, DeliveryTrip.status.in_((TRIP_OFFERED, TRIP_ACTIVE))
    )
    rows = db.scalars(
        select(Delivery)
        .join(Order, Order.id == Delivery.order_id)
        .where(
            Delivery.service == "day", Delivery.status == S.PENDING_ASSIGNMENT.value,
            Delivery.zone_id == zone.id, Delivery.deliver_on <= today, Order.payment_status.in_(HOLDS_MONEY),
            # Already on a run a rider is thinking about: this looks again every minute.
            func.coalesce(Delivery.trip_id.not_in(on_a_run), True),
            func.coalesce(Order.cancellation_status, "") != "requested",
        )
        .order_by(Delivery.created_at)
    ).all()
    doors: dict[uuid.UUID, list[Delivery]] = {}
    for d in rows:
        doors.setdefault(d.order_id, []).append(d)
    found = []
    for order_id, deliveries in doors.items():
        packages = {
            p.store_id: float(p.items_subtotal or 0)
            for p in db.scalars(select(OrderPackage).where(OrderPackage.order_id == order_id))
        }
        found.append(_Door(deliveries, sum(packages.get(d.vendor_id, 0.0) for d in deliveries)))
    return found


def _build_area(db: Session, zone: DeliveryZone, today: date, now: datetime) -> int:
    riders, doors = _riders_for(db, zone, today), _doors_waiting(db, zone, today)
    # A run can only be planned between places on the map, on a motorbike.
    fits = [
        d for d in doors
        if d.pin and all(trips.shop_pin(x) for x in d.deliveries)
        and not any(trips.has_large_item(db, x) for x in d.deliveries)
    ]
    least = max(int(zone.day_min_orders), 1)
    runs, used = [], 0
    if zone.day_runs_enabled and riders and len(fits) >= least:
        count = min(len(riders), len(fits) // least, max(1, math.ceil(len(fits) / MOST_DOORS)))
        for (booking, courier), slice_ in zip(riders, _slices(zone, fits, count), strict=False):
            chosen = _within_value(slice_[:MOST_DOORS], level_of(courier)[1], zone)
            if len(chosen) < least:
                continue
            trip = _draw_run(db, zone, today, chosen)
            _put_to(db, trip, booking, courier, now)
            runs.append({id(d) for d in chosen})
            used += 1
    taken = set().union(*runs) if runs else set()
    for door in doors:
        if id(door) not in taken:
            _send_alone(db, door)
    given = {t.courier_id for t in _open_runs(db, zone.id, today)}
    for booking, courier in riders:
        if courier.id not in given:
            booking.status = BOOKING_NO_RUN
            _tell(
                db, courier, "No run today",
                f"There weren't enough orders in {zone.name} for a full run. Go online for single deliveries instead.",
            )
    db.flush()
    return used


def _slices(zone: DeliveryZone, doors: list[_Door], count: int) -> list[list[_Door]]:
    """Cut the area like a cake around its centre, so runs don't cross, starting
    where the doors leave the widest gap."""
    def angle(door: _Door) -> float:
        return math.atan2(door.pin[0] - zone.center_latitude, door.pin[1] - zone.center_longitude)

    ordered = sorted(doors, key=angle)
    if count <= 1:
        return [ordered]
    turns = [angle(d) for d in ordered]
    gaps = [(turns[i] - turns[i - 1]) % (2 * math.pi) for i in range(len(turns))]
    start = gaps.index(max(gaps))
    ordered = ordered[start:] + ordered[:start]
    size, extra = divmod(len(ordered), count)
    out, at = [], 0
    for i in range(count):
        upto = at + size + (1 if i < extra else 0)
        out.append(ordered[at:upto])
        at = upto
    return out


def _within_value(doors: list[_Door], most: float, zone: DeliveryZone) -> list[_Door]:
    total, kept = 0.0, []
    for door in sorted(doors, key=lambda d: d.value):
        if total + door.value <= most:
            total += door.value
            kept.append(door)
    return kept


def _loop(start: tuple | None, pins: dict) -> list:
    """Nearest next, then straighten out any crossing."""
    left, route, here = dict(pins), [], start
    while left:
        key = min(left, key=lambda k: (trips._leg(here, left[k]) if here else 0, str(k)))
        route.append(key)
        here = left.pop(key)

    def length(order) -> Decimal:
        points = ([start] if start else []) + [pins[k] for k in order]
        return sum((trips._leg(a, b) for a, b in zip(points, points[1:], strict=False)), Decimal("0"))

    best, improved = length(route), True
    while improved:
        improved = False
        for i in range(len(route) - 1):
            for j in range(i + 1, len(route)):
                other = route[:i] + route[i:j + 1][::-1] + route[j + 1:]
                if (total := length(other)) < best:
                    route, best, improved = other, total, True
    return route


def _draw_run(db: Session, zone: DeliveryZone, today: date, doors: list[_Door]) -> DeliveryTrip:
    trip = DeliveryTrip(kind=TRIP_DAY, status=TRIP_OFFERED, zone_id=zone.id, run_date=today)
    db.add(trip)
    db.flush()
    for d in (d for door in doors for d in door.deliveries):
        earlier = trips.trip_of(db, d)
        d.trip_id = trip.id
        # Sessions don't autoflush, and what follows reads the trip back.
        db.flush()
        if earlier is not None:
            trips.close_if_over(db, earlier)
    plan_route(db, trip, zone)
    return trip


def plan_route(db: Session, trip: DeliveryTrip, zone: DeliveryZone) -> None:
    """Shops first, then doors; measure it and price it."""
    job = trips.members(db, trip)
    shops = {d.vendor_id: trips.shop_pin(d) for d in job}
    doors = {d.order_id: trips.door_pin(d) for d in job}
    collect = _loop(None, shops)
    deliver = _loop(shops[collect[-1]], doors)
    for d in job:
        d.pickup_stop, d.dropoff_stop = collect.index(d.vendor_id), deliver.index(d.order_id)
    points = [shops[k] for k in collect] + [doors[k] for k in deliver]
    km = sum((trips._leg(a, b) for a, b in zip(points, points[1:], strict=False)), Decimal("0"))
    start, distance = money(zone.day_start_pay), (money(zone.rider_per_km) * km).quantize(Decimal("0.01"))
    each = money(zone.day_per_order) * len(doors)
    bonus = money(zone.busy_bonus) if zone.busy_active else money(0)
    subtotal = start + distance + each
    top_up = max(Decimal("0"), money(zone.day_min_pay) - subtotal)
    trip.distance_km = float(km)
    trip.rider_pay_amount = float(subtotal + top_up + bonus)
    trip.rider_pay_breakdown = {
        "zone": zone.name, "start": float(start), "distance": float(distance), "orders": float(each),
        "minimum_top_up": float(top_up), "bonus": float(bonus), "total": trip.rider_pay_amount,
        "distance_km": float(km), "doors": len(doors), "shops": len(shops),
    }
    trips.share_pay(trip, sorted(job, key=lambda d: (d.dropoff_stop, d.pickup_stop, str(d.id))))
    db.flush()


def _send_alone(db: Session, door: _Door) -> None:
    from app.services.delivery_dispatch_service import open_offer

    for d in door.deliveries:
        if d.deliver_on is not None:
            d.service = "fast"
    open_offer(db, door.deliveries[0], actor_type="system", force_open_pool=True)


def _put_to(db: Session, trip: DeliveryTrip, booking: DayBooking, courier: Courier, now: datetime) -> None:
    trip.courier_id, trip.status = courier.id, TRIP_OFFERED
    trip.respond_by = now + timedelta(minutes=MINUTES_TO_ANSWER)
    booking.status, booking.trip_id = BOOKING_RUNNING, trip.id
    b = trip.rider_pay_breakdown
    _tell(
        db, courier, f"Your day is ready: GH₵{trip.rider_pay_amount:.2f}",
        f"{b['doors']} orders from {b['shops']} shops, {trip.distance_km:.0f} km. Open the app to accept.",
    )


def _tell(db: Session, courier: Courier, title: str, body: str) -> None:
    from app.services.delivery_notifications import notify_user

    notify_user(
        db, db.get(User, courier.user_id), kind="courier_day_run", title=title, body=body, accent="success",
        action_label="Open", route_type="courier_day", route_target_id=str(courier.id),
    )


def _open_runs(db: Session, zone_id: uuid.UUID, today: date) -> list[DeliveryTrip]:
    return list(
        db.scalars(
            select(DeliveryTrip).where(
                DeliveryTrip.zone_id == zone_id, DeliveryTrip.run_date == today,
                DeliveryTrip.status.in_((TRIP_OFFERED, TRIP_ACTIVE)),
            )
        )
    )


# --------------------------------------------------------------------------
# The rider's answer
# --------------------------------------------------------------------------


def run_for(db: Session, courier: Courier) -> DeliveryTrip | None:
    """The run waiting for this rider's answer, if any."""
    return db.scalar(
        select(DeliveryTrip).where(
            DeliveryTrip.kind == TRIP_DAY, DeliveryTrip.courier_id == courier.id,
            DeliveryTrip.status == TRIP_OFFERED,
        ).order_by(DeliveryTrip.created_at).limit(1)
    )


def _my_open_run(db: Session, courier: Courier, trip_id: uuid.UUID) -> tuple[DeliveryTrip, list[Delivery]]:
    first = db.scalar(select(Delivery.id).where(Delivery.trip_id == trip_id).limit(1))
    job = trips.lock_job(db, first) if first else []
    trip = db.scalar(
        select(DeliveryTrip).where(DeliveryTrip.id == trip_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    if trip is None or trip.courier_id != courier.id or trip.status != TRIP_OFFERED or not job:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This run is no longer waiting for you.")
    return trip, trips.members(db, trip)


def accept_run(db: Session, user: User, courier: Courier, trip_id: uuid.UUID) -> None:
    from app.controllers.courier_controller import hand_to_rider
    from app.services.delivery_codes import new_code
    from app.services.delivery_realtime import queue_assigned

    _require_odos_rider(courier)
    trip, job = _my_open_run(db, courier, trip_id)
    db.execute(select(Courier.id).where(Courier.id == courier.id).with_for_update())
    if trips.jobs_held(db, courier.id) or trips.helping_or_stuck(db, courier.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Finish the delivery you're carrying, then start your day."
        )
    # One code per shop, however many packages the rider collects there.
    code = {shop: new_code() for shop in {d.vendor_id for d in job}}
    told: set[uuid.UUID] = set()
    for d in job:
        hand_to_rider(
            db, d, courier, "assign", actor_type="courier", actor_user_id=user.id,
            context={"trip_id": str(trip.id)}, tell_shopper=d.order_id not in told, pickup_code=code[d.vendor_id],
        )
        told.add(d.order_id)
    trips.taken(db, job[0], courier)
    trip.respond_by = None
    courier.is_online, courier.missed_offers = True, 0
    queue_assigned(db, job[0], by="claim")
    db.commit()


def decline_run(db: Session, courier: Courier, trip_id: uuid.UUID, *, now: datetime | None = None) -> None:
    trip, _ = _my_open_run(db, courier, trip_id)
    _pass_on(db, trip, now or datetime.now(UTC))
    db.commit()


def _pass_on(db: Session, trip: DeliveryTrip, now: datetime) -> None:
    """To the next rider who booked this area, or split up if there is none."""
    before = trip.courier_id
    trip.declined_courier_ids = [*trip.declined_courier_ids, str(before)]
    booking = db.scalar(select(DayBooking).where(DayBooking.trip_id == trip.id, DayBooking.courier_id == before))
    if booking is not None:
        booking.status, booking.trip_id = BOOKING_CANCELLED, None
    zone = db.get(DeliveryZone, trip.zone_id)
    value = sum(d.value for d in _doors_of(db, trip))
    waiting = db.execute(
        select(DayBooking, Courier).join(Courier, Courier.id == DayBooking.courier_id).where(
            DayBooking.zone_id == trip.zone_id, DayBooking.run_date == trip.run_date,
            DayBooking.status.in_((BOOKED, BOOKING_NO_RUN)), Courier.status == COURIER_ACTIVE,
        ).order_by(DayBooking.created_at)
    ).all()
    for other, courier in waiting:
        if (
            str(courier.id) not in trip.declined_courier_ids and level_of(courier)[1] >= value
            and not trips.jobs_held(db, courier.id) and not trips.helping_or_stuck(db, courier.id)
        ):
            _put_to(db, trip, other, courier, now)
            return
    logger.info("Run %s in %s found no rider; splitting it up", trip.id, zone.name if zone else "?")
    doors = _doors_of(db, trip)
    trip.status, trip.courier_id, trip.finished_at = TRIP_CANCELLED, None, now
    for door in doors:
        for d in door.deliveries:
            d.trip_id = None
        db.flush()
        _regroup(db, door)
        _send_alone(db, door)


def _doors_of(db: Session, trip: DeliveryTrip) -> list[_Door]:
    doors: dict[uuid.UUID, list[Delivery]] = {}
    for d in trips.members(db, trip):
        doors.setdefault(d.order_id, []).append(d)
    return [
        _Door(
            group,
            sum(
                float(p.items_subtotal or 0)
                for p in db.scalars(select(OrderPackage).where(OrderPackage.order_id == order_id))
                if p.store_id in {d.vendor_id for d in group}
            ),
        )
        for order_id, group in doors.items()
    ]


def _regroup(db: Session, door: _Door) -> None:
    """Off the run, an order from several shops is a combined trip again, and
    everything is priced for a rider going out just for it."""
    from app.models.delivery_trip import TRIP_COMBINED
    from app.services.delivery_zone_service import freeze_rider_pay

    if len(door.deliveries) > 1:
        trip = DeliveryTrip(kind=TRIP_COMBINED, order_id=door.deliveries[0].order_id)
        db.add(trip)
        db.flush()
        for d in door.deliveries:
            d.trip_id = trip.id
        db.flush()
        trips.price_combined(db, trip)
        return
    only = door.deliveries[0]
    only.pickup_stop = only.dropoff_stop = 0
    only.rider_pay_amount = only.rider_pay_breakdown = None
    freeze_rider_pay(db, only)


def pass_on_unanswered(db: Session, *, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    for trip_id in db.scalars(
        select(DeliveryTrip.id).where(
            DeliveryTrip.kind == TRIP_DAY, DeliveryTrip.status == TRIP_OFFERED, DeliveryTrip.respond_by < now
        )
    ).all():
        first = db.scalar(select(Delivery.id).where(Delivery.trip_id == trip_id).limit(1))
        if first is not None:
            trips.lock_job(db, first)
        trip = db.scalar(
            select(DeliveryTrip).where(DeliveryTrip.id == trip_id).with_for_update()
            .execution_options(populate_existing=True)
        )
        if trip.status == TRIP_OFFERED and trip.respond_by is not None and trip.respond_by < now:
            _pass_on(db, trip, now)
        db.commit()


def process_day_runs() -> None:
    from app.core.database import SessionLocal

    if not settings.courier_dispatch_enabled:
        return
    db = SessionLocal()
    try:
        build_runs(db)
        pass_on_unanswered(db)
        trips.offer_ahead(db, datetime.now(UTC))
        trips.chase_late_shops(db, datetime.now(UTC))
        remind_uncollected(db)
        cash_out_for_the_day(db)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
