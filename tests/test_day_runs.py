"""My day: booking, drawing up runs at the cut-off, and riding one."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import Courier, DayBooking, Delivery, DeliveryOffer, DeliveryTrip, Store
from app.services import day_run_service as runs
from app.services import delivery_codes as codes
from app.services import trip_service as trips
from app.services.delivery_service import ACCRA_TZ
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    _zone,
    clean_zones,
    client_as,
    dispatch_on,
    make_rider,
    make_vendor,
)
from tests.test_trips import basket, road  # noqa: F401  (fixtures)

pytestmark = requires_db

MONDAY = date(2027, 1, 4)
SHOP = (5.6037, -0.1870)


def at(hour, minute=0, day=MONDAY):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=ACCRA_TZ)


@pytest.fixture
def day(db, basket, road, monkeypatch):  # noqa: F811
    """`orders` packed for Monday in one area, and as many riders booked as asked."""
    zone = _zone(db)

    def _make(orders=5, riders=1, make_rider=None, shops=1):
        # Everything is packed on Monday morning, before the lists close.
        monkeypatch.setattr(runs, "lists_closed", lambda *a, **k: False)
        made = []
        for n in range(orders):
            home = (5.60 + 0.006 * (n + 1), -0.19 + 0.004 * (n % 3))
            shopper, order, owners = basket(*[SHOP] * shops, grouped=shops > 1, home=home)
            order.deliver_on = MONDAY
            for package in order.packages:
                db.get(Store, package.store_id).delivery_mode = "odos"
            db.flush()
            for owner in owners:
                assert road.pack(owner, order).status_code == 200
            made.append((shopper, order))
        booked = [road.rider] + [make_rider(name=f"Rider {n}")[1] for n in range(riders - 1)] if riders else []
        for rider in booked:
            db.add(DayBooking(courier_id=rider.id, zone_id=zone.id, run_date=MONDAY))
        db.flush()
        monkeypatch.undo()
        from app.core.config import settings

        monkeypatch.setattr(settings, "courier_dispatch_enabled", True)
        return zone, made, booked

    return _make


def test_day_orders_wait_for_the_run(db, day):
    day(orders=5, riders=1)
    assert db.scalar(select(DeliveryOffer)) is None
    assert {d.status for d in db.scalars(select(Delivery))} == {"pending_assignment"}
    assert runs.build_runs(db, now=at(11, 59)) == 0


def test_a_whole_day_from_booking_to_the_last_door(db, day, road):  # noqa: F811
    zone, orders, _ = day(orders=5, riders=1)
    assert runs.build_runs(db, now=at(12, 1)) == 1
    assert runs.build_runs(db, now=at(12, 2)) == 0, "drawn up once"
    assert db.scalar(select(DeliveryOffer)) is None, "nobody else is asked while the rider decides"
    assert {d.service for d in db.scalars(select(Delivery))} == {"day"}
    offer = road.as_rider("get", "/days/run").json()
    assert offer["orders"] == 5 and offer["trip"]["rider_pay_amount"] >= zone.day_min_pay
    doors = [s for s in offer["trip"]["stops"] if s["kind"] == "door"]
    assert len(doors) == 5 and all(s["name"] is None and s["latitude"] is None for s in doors)
    assert road.as_rider("get", "/home").json()["run_waiting"] is True

    taken = road.as_rider("post", f"/days/runs/{offer['trip']['id']}/accept")
    assert taken.status_code == 200, taken.text
    codes_at_shops = {
        (d.vendor_id, codes.pickup_code_for_holder(d)) for d in db.scalars(select(Delivery))
    }
    assert len(codes_at_shops) == len({shop for shop, _ in codes_at_shops}), "one code a shop"
    while (road.now()["status"]) in ("accepted", "arrived_at_pickup"):
        road.collect()
    seen = []
    by_order = {str(order.id): (shopper, order) for shopper, order in orders}
    while (step := road.now()) is not None:
        order_id = str(db.get(Delivery, uuid.UUID(step["id"])).order_id)
        seen.append(order_id)
        step_id = step["id"]
        road.tap("start-dropoff")
        [code] = road.shopper_code(*by_order[order_id])
        assert road.hand_over(code).status_code == 200
    assert len(seen) == len(set(seen)) == 5
    trip = db.scalar(select(DeliveryTrip))
    db.refresh(trip)
    assert trip.status == "done"
    assert runs._booking(db, db.scalar(select(DayBooking)))["finished"] is True
    from tests.test_trips import _paid

    assert _paid(db, road.rider) == trip.rider_pay_amount
    told = road.as_rider("get", f"/deliveries/{step_id}").json()
    assert told["delivery"]["came_by"] == "day"
    last = [e["event"] for e in told["events"]]
    assert last.index("begin_delivery_verification") < last.index("complete_delivery") < last.index("rider_credited")


def test_shoppers_see_only_their_own_stretch(db, day, road, client_as):  # noqa: F811
    _, orders, _ = day(orders=4, riders=1)
    runs.build_runs(db, now=at(12, 1))
    trip_id = road.as_rider("get", "/days/run").json()["trip"]["id"]
    road.as_rider("post", f"/days/runs/{trip_id}/accept")
    while road.now()["status"] == "accepted":
        road.collect()
    road.rider.current_latitude, road.rider.current_longitude = SHOP
    road.rider.location_updated_at = datetime.now(UTC)
    road.tap("start-dropoff")
    going_to = db.get(Delivery, uuid.UUID(road.now()["id"])).order_id
    live, before = {}, {}
    for shopper, order in orders:
        [track] = client_as(shopper).get(f"/api/orders/{order.id}/tracking").json()["packages"]
        live[order.id], before[order.id] = track["is_live"], track["stops_before"]
    assert [o for o, on in live.items() if on] == [going_to]
    assert before[going_to] is None and sorted(b for b in before.values() if b is not None) == [1, 2, 3]


def test_nobody_home_is_tried_again_at_the_end(db, day, road):  # noqa: F811
    day(orders=4, riders=1)
    runs.build_runs(db, now=at(12, 1))
    trip_id = road.as_rider("get", "/days/run").json()["trip"]["id"]
    road.as_rider("post", f"/days/runs/{trip_id}/accept")
    while road.now()["status"] == "accepted":
        road.collect()
    missed = road.now()["id"]
    road.tap("start-dropoff")
    road.tap("arrive-at-customer")
    road.tap("report-customer-unavailable", reason="customer_unavailable")
    after = road.now()
    assert after["id"] != missed
    assert [s["state"] for s in after["trip"]["stops"] if s["delivery_id"] == missed and s["kind"] == "door"] == ["retry"]


def test_too_few_orders_go_out_one_by_one(db, day, road):  # noqa: F811
    day(orders=2, riders=1)
    assert runs.build_runs(db, now=at(12, 1)) == 0
    assert len(db.scalars(select(DeliveryOffer).where(DeliveryOffer.status == "open")).all()) == 2
    assert db.scalar(select(DayBooking)).status == "no_run"
    assert road.as_rider("get", "/days/run").json() is None


def test_nobody_booked(db, day):
    day(orders=5, riders=0)
    assert runs.build_runs(db, now=at(12, 1)) == 0
    assert len(db.scalars(select(DeliveryOffer).where(DeliveryOffer.status == "open")).all()) == 5


def test_two_riders_share_a_big_day(db, day, make_rider):  # noqa: F811
    day(orders=16, riders=2, make_rider=make_rider)
    assert runs.build_runs(db, now=at(12, 1)) == 2
    sizes = [len(trips.members(db, t)) for t in db.scalars(select(DeliveryTrip))]
    assert sorted(sizes) == [8, 8]


def test_a_no_goes_to_the_next_rider_then_the_run_splits_up(db, day, road, make_rider, client_as):  # noqa: F811
    _, _, booked = day(orders=5, riders=2, make_rider=make_rider)
    runs.build_runs(db, now=at(12, 1))
    trip = db.scalar(select(DeliveryTrip))
    first = trip.courier_id
    runs.decline_run(db, db.get(Courier, first), trip.id, now=at(12, 5))
    assert trip.courier_id not in (None, first) and trip.status == "offered"
    runs.pass_on_unanswered(db, now=at(12, 30))
    db.refresh(trip)
    assert trip.status == "cancelled"
    assert len(db.scalars(select(DeliveryOffer).where(DeliveryOffer.status == "open")).all()) == 5
    assert all(d.trip_id is None and d.rider_pay_amount for d in db.scalars(select(Delivery)))


def test_an_order_from_two_shops_stays_together_on_a_run(db, day, road):  # noqa: F811
    day(orders=4, riders=1, shops=2)
    runs.build_runs(db, now=at(12, 1))
    offer = road.as_rider("get", "/days/run").json()
    assert offer["orders"] == 4 and len(offer["trip"]["stops"]) == offer["shops"] + 4


def test_a_new_rider_isnt_handed_a_fortune(db, day, road):  # noqa: F811
    zone, orders, _ = day(orders=6, riders=1)
    for _, order in orders[:2]:
        order.packages[0].items_subtotal = 2900
    db.flush()
    runs.build_runs(db, now=at(12, 1))
    trip = db.scalar(select(DeliveryTrip))
    value = sum(d.order.packages[0].items_subtotal for d in trips.members(db, trip))
    assert value <= runs.level_of(road.rider)[1]


def test_booking_rules(db, road, client_as, make_rider, make_vendor):  # noqa: F811
    zone = _zone(db)
    now = at(9)
    booked = runs.book_day(db, road.rider, zone.id, MONDAY, now=now)
    again = runs.book_day(db, road.rider, zone.id, MONDAY, now=now)
    assert booked["id"] == again["id"], "one a day"
    for day_, hour in ((MONDAY, 13), (MONDAY - timedelta(days=1), 9), (MONDAY + timedelta(days=30), 9)):
        with pytest.raises(Exception, match="can't be booked"):
            runs.book_day(db, road.rider, zone.id, day_, now=at(hour))
    _, store = make_vendor()
    _, shops_own = make_rider(vendor_id=store.id)
    with pytest.raises(Exception, match="ride for a shop"):
        runs.book_day(db, shops_own, zone.id, MONDAY, now=now)
    seen = road.as_rider("get", "/days").json()
    assert all(date.fromisoformat(d["date"]).weekday() != 6 for d in seen["days"])
    assert road.as_rider("delete", f"/days/bookings/{booked['id']}").status_code == 204


def test_a_phone_hears_of_a_change_only_once_it_is_saved(db, road, monkeypatch):
    from app.controllers.notification_controller import create_notification_event
    from app.services.realtime_service import realtime_manager

    heard = []
    monkeypatch.setattr(realtime_manager, "publish_many_user_event_sync", lambda ids, kind, body: heard.append((ids, kind)))
    user = road.rider.user
    create_notification_event(db, user, kind="courier_offline", title="You're offline now", body="", icon="power")
    assert heard == []
    db.commit()
    assert ([str(user.id)], "notification.created") in heard
