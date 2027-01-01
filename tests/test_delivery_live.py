"""Live delivery: positions and who may see them, routes, busy areas, rider
ratings, returns, and the messages sent along the way.

The routing server is never called: tests that need a road replace
routing_service._get.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta

import pytest
import requests
from fastapi import HTTPException
from sqlalchemy import func, select

from app.core.config import settings
from app.models import (
    Delivery,
    DeliveryEvent,
    DeliveryStatus,
    NotificationEvent,
    OrderPackage,
)
from app.services import routing_service as routing
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    DISPATCHER,
    _ready,
    _zone,
    clean_zones,
    client_as,
    dispatch_on,
    make_paid_order,
    make_rider,
    make_vendor,
    rbac_admin,
)
from tests.test_delivery_stage2 import (  # noqa: F401  (fixtures)
    SENTINEL,
    _verify_dropoff,
    _verify_pickup,
    run,
    sentinel_codes,
)

pytestmark = requires_db

SHOP = (5.6037, -0.1870)
HOME = (5.6400, -0.1550)
#: A made-up L-shaped road from the shop: north, then east to the customer.
CORNER = (5.6400, -0.1870)


def _osrm(points, *, duration=600.0, name="Oxford Street"):
    lnglat = [[p[1], p[0]] for p in points]
    legs = [routing._meters(a, b) for a, b in zip(points, points[1:], strict=False)]
    total = sum(legs)
    steps = [
        {
            "distance": d, "duration": duration * d / total, "name": name if i else "High Street",
            "maneuver": {
                "type": "turn" if i else "depart", "modifier": "right", "bearing_after": 0,
                "location": lnglat[i],
            },
        }
        for i, d in enumerate(legs)
    ]
    steps.append(
        {"distance": 0, "duration": 0, "name": name,
         "maneuver": {"type": "arrive", "modifier": "left", "location": lnglat[-1]}}
    )
    return {
        "code": "Ok",
        "routes": [{
            "distance": total, "duration": duration,
            "geometry": {"coordinates": lnglat}, "legs": [{"steps": steps}],
        }],
    }


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(routing, "_clock", lambda: now[0])
    return now


@pytest.fixture
def server(monkeypatch, clock):
    """A stand-in routing server that records every call."""
    calls: list[tuple] = []

    def _get(base, origin, destination):
        calls.append((origin, destination))
        return _osrm([origin, (destination[0], origin[1]), destination])

    monkeypatch.setattr(settings, "routing_base_url", "http://routing.test")
    monkeypatch.setattr(routing, "_get", _get)
    return calls


@pytest.fixture
def live(db, run):
    """A claimed run whose customer has a map pin."""
    r = run()
    r.delivery.dropoff_latitude, r.delivery.dropoff_longitude = HOME
    db.flush()
    return r


def _ping(client, at, **extra):
    return client.patch("/api/courier/location", json={"latitude": at[0], "longitude": at[1], **extra})


def _go(client, r, path, **body):
    response = client.post(f"/api/courier/deliveries/{r.delivery.id}/{path}", json=body or None)
    assert response.status_code == 200, response.text
    return response.json()


def _shopper(db, r):
    from app.models import User

    return db.get(User, r.order.user_id)


def _track(client_as, db, r):
    response = client_as(_shopper(db, r)).get(f"/api/orders/{r.order.id}/tracking")
    assert response.status_code == 200, response.text
    return response.json()["packages"][0]


def _told(db, user_id, **where) -> list[NotificationEvent]:
    return list(db.scalars(select(NotificationEvent).filter_by(user_id=user_id, **where)).all())


# --------------------------------------------------------------------------
# Pings
# --------------------------------------------------------------------------


def test_a_ping_keeps_heading_and_ignores_older_ones(db, live, client_as):
    rider = client_as(live.rider_user)
    now = datetime.now(UTC)
    assert _ping(rider, SHOP, heading=90, speed=8.5, accuracy=12, recorded_at=now.isoformat()).status_code == 204
    db.refresh(live.courier)
    assert (live.courier.current_heading, live.courier.current_speed) == (90, 8.5)
    assert live.courier.location_updated_at == now

    old = (now - timedelta(seconds=30)).isoformat()
    assert _ping(rider, HOME, recorded_at=old).status_code == 204
    db.refresh(live.courier)
    assert (live.courier.current_latitude, live.courier.current_heading) == (SHOP[0], 90)

    # "Unknown" readings don't lose the position, and never keep an old heading.
    assert _ping(rider, HOME, heading=-1, speed=-1, accuracy=-1).status_code == 204
    db.refresh(live.courier)
    assert (live.courier.current_latitude, live.courier.current_heading) == (HOME[0], None)

    # A phone clock running ahead can't freeze the map.
    ahead = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    assert _ping(rider, SHOP, recorded_at=ahead).status_code == 204
    assert _ping(rider, HOME).status_code == 204
    db.refresh(live.courier)
    assert live.courier.current_latitude == HOME[0]


def test_a_ping_while_off_duty_is_refused(db, make_rider, client_as):
    user, courier = make_rider(online=False)
    assert _ping(client_as(user), SHOP).status_code == 409
    db.refresh(courier)
    assert courier.current_latitude is None


# --------------------------------------------------------------------------
# Who sees what
# --------------------------------------------------------------------------


def test_shopper_and_shop_follow_the_rider(db, live, client_as, server):
    _ping(client_as(live.rider_user), (5.6000, -0.1900), heading=45)
    for track in (
        _track(client_as, db, live),
        client_as(live.vendor_user).get(f"/api/vendor/orders/{live.order.id}/tracking").json(),
    ):
        assert track["delivery_id"] == str(live.delivery.id)
        assert track["package_id"] == str(live.package.id)
        assert track["is_live"] is True and track["is_stale"] is False
        rider = track["rider"]
        assert (rider["first_name"], rider["latitude"], rider["heading"]) == ("Kofi", 5.6, 45)
        assert track["route"]["source"] == "road" and "steps" not in track["route"]
        # Heading to the shop first, not the customer.
        assert track["route"]["coordinates"][-1] == [SHOP[1], SHOP[0]]
        assert track["eta_minutes"] == 10 and track["eta_at"]
    assert len(server) == 1

    _verify_pickup(db, live)
    assert _track(client_as, db, live)["route"]["coordinates"][-1] == [HOME[1], HOME[0]]


def test_no_position_from_before_the_rider_accepted(db, live, client_as):
    live.courier.current_latitude, live.courier.current_longitude = SHOP
    live.courier.location_updated_at = live.delivery.accepted_at - timedelta(seconds=1)
    db.flush()
    track = _track(client_as, db, live)
    assert track["is_live"] is False and track["route"] is None and track["eta_minutes"] is None
    assert track["rider"]["first_name"] == "Kofi"
    assert track["rider"]["latitude"] is None and track["rider"]["updated_at"] is None


def test_a_position_abroad_is_not_shown(db, live, client_as):
    assert _ping(client_as(live.rider_user), (48.8, 2.3)).status_code == 204
    track = _track(client_as, db, live)
    assert track["is_live"] is False and track["eta_minutes"] is None
    assert track["rider"]["latitude"] is None


def test_a_second_rider_starts_their_own_clock(db, live, make_rider, client_as):
    """Released and taken by someone else: the acceptance time is theirs."""
    from app.controllers.courier_controller import claim_delivery_offer
    from tests.test_delivery_stage1 import _open_offer

    live.delivery.accepted_at = datetime.now(UTC) - timedelta(hours=2)
    db.flush()
    _go(client_as(live.rider_user), live, "release")
    other_user, other = make_rider(name="Esi Owusu")
    other.current_latitude, other.current_longitude = HOME
    other.location_updated_at = datetime.now(UTC) - timedelta(hours=1)
    db.flush()
    claim_delivery_offer(db, other_user, _open_offer(db, live.delivery).id)
    track = _track(client_as, db, live)
    assert track["rider"]["first_name"] == "Esi" and track["is_live"] is False


def test_strangers_and_other_shops_get_nothing(db, live, client_as, make_user, make_vendor, make_rider):
    _ping(client_as(live.rider_user), SHOP)
    other_shop, _ = make_vendor()
    other_rider, _ = make_rider()
    order, delivery = live.order.id, live.delivery.id
    assert client_as(make_user()).get(f"/api/orders/{order}/tracking").status_code == 404
    assert client_as(live.vendor_user).get(f"/api/orders/{order}/tracking").status_code == 404
    assert client_as(other_shop).get(f"/api/vendor/orders/{order}/tracking").status_code == 404
    assert client_as(make_user()).get(f"/api/vendor/orders/{order}/tracking").status_code == 403
    assert client_as(other_rider).get(
        f"/api/courier/deliveries/{delivery}/route", params={"latitude": 5.6, "longitude": -0.18}
    ).status_code == 404
    assert client_as(other_shop).post(f"/api/vendor/orders/{order}/confirm-return").status_code == 404


def test_another_shop_on_the_same_order_sees_only_its_own(db, live, make_vendor, client_as):
    from app.models import OrderItem

    _ping(client_as(live.rider_user), SHOP)
    second_user, second = make_vendor()
    live.order.items.append(
        OrderItem(product_id="p2", title="Other", quantity=1, unit_price=5, line_total=5,
                  vendor_user_id=second_user.id, store_id=second.id)
    )
    db.flush()
    response = client_as(second_user).get(f"/api/vendor/orders/{live.order.id}/tracking")
    assert response.status_code == 200 and response.json() is None


@pytest.mark.parametrize(
    "ended", [s.value for s in DeliveryStatus if s.value in {"delivered", "returned", "cancelled", "disputed", "delivery_failed"}]
)
def test_position_disappears_the_moment_the_delivery_ends(db, live, client_as, ended):
    _ping(client_as(live.rider_user), SHOP)
    assert _track(client_as, db, live)["is_live"] is True
    live.delivery.status = ended
    db.flush()
    shop = client_as(live.vendor_user).get(f"/api/vendor/orders/{live.order.id}/tracking").json()
    for track in (_track(client_as, db, live), shop):
        assert track["is_live"] is False and track["route"] is None and track["eta_at"] is None
        assert track["rider"]["latitude"] is None and track["rider"]["longitude"] is None


def test_position_is_gone_after_a_real_handover(db, live, client_as):
    rider = client_as(live.rider_user)
    _verify_pickup(db, live)
    _ping(rider, HOME)
    _verify_dropoff(db, live)
    track = _track(client_as, db, live)
    assert track["status"] == "delivered" and track["is_live"] is False
    assert track["rider"]["latitude"] is None
    # Still online, so it counts for finding the nearest rider, and still nobody sees it.
    assert _ping(client_as(live.rider_user), SHOP).status_code == 204
    assert _track(client_as, db, live)["rider"]["latitude"] is None


def test_codes_phones_and_addresses_never_appear_in_tracking(db, live, client_as):
    def seen():
        shop = client_as(live.vendor_user).get(f"/api/vendor/orders/{live.order.id}/tracking").json()
        text = json.dumps([_track(client_as, db, live), shop])
        for secret in (SENTINEL, "code", "phone", live.rider_user.phone_number, "0201234567", "Oxford", "Ama"):
            assert secret not in text, secret

    _ping(client_as(live.rider_user), SHOP)
    seen()
    _verify_pickup(db, live)
    seen()
    _verify_dropoff(db, live)
    seen()


def test_stale_position_is_marked_and_has_no_arrival_time(db, live, client_as):
    live.delivery.accepted_at = datetime.now(UTC) - timedelta(minutes=10)
    live.courier.current_latitude, live.courier.current_longitude = 5.6, -0.19
    live.courier.location_updated_at = datetime.now(UTC) - timedelta(minutes=3)
    db.flush()
    track = _track(client_as, db, live)
    assert track["is_live"] and track["is_stale"]
    assert track["route"]["source"] == "straight" and track["eta_minutes"] is None


def test_timeline_is_in_order_and_says_each_thing_once(db, live, client_as):
    _verify_pickup(db, live)  # writes three moves in one transaction
    labels = [e["label"] for e in _track(client_as, db, live)["timeline"]]
    assert labels == [
        "Finding a rider", "Rider is heading to the shop", "Rider is at the shop", "Rider has your order",
    ]


def test_order_without_a_delivery_has_no_tracks(db, make_vendor, make_paid_order, client_as):
    from app.models import User

    vendor_user, store = make_vendor()
    order = make_paid_order(vendor_user, store)
    body = client_as(db.get(User, order.user_id)).get(f"/api/orders/{order.id}/tracking").json()
    assert body["packages"] == [] and body["server_time"]
    assert client_as(vendor_user).get(f"/api/vendor/orders/{order.id}/tracking").json() is None


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


def test_rider_gets_steps_to_the_current_stop(db, live, client_as, server):
    rider = client_as(live.rider_user)
    path = f"/api/courier/deliveries/{live.delivery.id}/route"
    route = rider.get(path, params={"latitude": 5.60, "longitude": -0.19}).json()
    assert route["coordinates"][-1] == [SHOP[1], SHOP[0]]
    assert [s["instruction"] for s in route["steps"]] == [
        "Head north on High Street", "Turn right onto Oxford Street", "You've arrived, it's on your left",
    ]
    _verify_pickup(db, live)
    assert rider.get(path, params={"latitude": 5.60, "longitude": -0.19}).json()["coordinates"][-1] == [HOME[1], HOME[0]]
    _go(rider, live, "fail-delivery", reason="No answer")
    assert rider.get(path, params={"latitude": 5.60, "longitude": -0.19}).json()["coordinates"][-1] == [SHOP[1], SHOP[0]]


def test_route_without_a_pin_or_after_the_end_says_so(db, live, client_as):
    rider = client_as(live.rider_user)
    path = f"/api/courier/deliveries/{live.delivery.id}/route?latitude=5.6&longitude=-0.19"
    live.delivery.pickup_latitude = None
    db.flush()
    assert "no map pin" in rider.get(path).json()["detail"]
    live.delivery.status = "delivered"
    db.flush()
    assert rider.get(path).status_code == 409


def test_many_watchers_cost_one_call_and_no_open_transaction(db, live, client_as, server, monkeypatch):
    held: list[bool] = []
    stand_in = routing._get
    monkeypatch.setattr(routing, "_get", lambda *a: (held.append(db.in_transaction()), stand_in(*a))[1])
    _ping(client_as(live.rider_user), (5.6000, -0.1900))
    for _ in range(10):
        _track(client_as, db, live)
        client_as(live.vendor_user).get(f"/api/vendor/orders/{live.order.id}/tracking")
    assert len(server) == 1
    assert held == [False]


def test_the_last_route_is_reused_while_the_rider_stays_near_it(server, clock):
    first = routing.route_for_leg("d", SHOP, HOME)
    assert first["source"] == "road" and first["duration_s"] == 600
    clock[0] += 60
    half = routing.route_for_leg("d", (5.62185, -0.18705), HOME)  # half-way up, 5 m to the side
    assert len(server) == 1
    assert half["distance_m"] < first["distance_m"]
    assert half["steps"][0]["instruction"] == "Continue on High Street"
    assert half["steps"][0]["distance_m"] == pytest.approx(first["steps"][0]["distance_m"] / 2, rel=0.01)
    late = routing.route_for_leg("d", (5.6400, -0.1600), HOME)
    assert [s["type"] for s in late["steps"]] == ["continue", "arrive"]

    # Off it: one new call, then not again for a while however far they stray.
    clock[0] += 60
    routing.route_for_leg("d", (5.6100, -0.1700), HOME)
    assert len(server) == 2
    clock[0] += 5
    assert routing.route_for_leg("d", (5.6100, -0.2100), HOME)["source"] == "straight"
    assert len(server) == 2


def test_one_call_a_second_across_all_deliveries(server, clock):
    assert routing.route_for_leg("a", SHOP, HOME)["source"] == "road"
    assert routing.route_for_leg("b", (5.55, -0.20), HOME)["source"] == "straight"
    clock[0] += 1.1
    assert routing.route_for_leg("b", (5.55, -0.20), HOME)["source"] == "road"
    # The same rounded ends need no call at all.
    assert routing.route_for_leg("c", (5.550001, -0.200001), HOME)["source"] == "road"
    assert len(server) == 2


def test_simultaneous_watchers_share_one_fetch(server, clock, monkeypatch):
    started, finish = threading.Event(), threading.Event()
    stand_in = routing._get

    def slow(*args):
        started.set()
        finish.wait(5)
        return stand_in(*args)

    monkeypatch.setattr(routing, "_get", slow)
    results: list[dict] = []
    first = threading.Thread(target=lambda: results.append(routing.route_for_leg("d", SHOP, HOME)))
    first.start()
    assert started.wait(5)
    clock[0] += 5  # the rate limit is not what holds the second one back
    assert routing.route_for_leg("d", SHOP, HOME)["source"] == "straight"
    finish.set()
    first.join(5)
    assert results[0]["source"] == "road" and len(server) == 1


@pytest.mark.parametrize("failure", [requests.Timeout("http://x/-0.1,5.6"), ValueError("not json")])
def test_failures_fall_back_and_pause_the_calls(clock, monkeypatch, caplog, failure):
    calls = []

    def broken(*args):
        calls.append(args)
        raise failure

    monkeypatch.setattr(settings, "routing_base_url", "http://routing.test")
    monkeypatch.setattr(routing, "_get", broken)
    route = routing.route_for_leg("d", SHOP, HOME)
    assert route["source"] == "straight" and route["steps"] == []
    km = routing._meters(SHOP, HOME) / 1000 * 1.3
    assert route["distance_m"] == pytest.approx(km * 1000, abs=1)
    assert route["duration_s"] == pytest.approx(km / 24 * 3600, abs=1)
    clock[0] += 20
    routing.route_for_leg("other", SHOP, CORNER)
    assert len(calls) == 1
    clock[0] += 15
    routing.route_for_leg("other", SHOP, CORNER)
    assert len(calls) == 2
    assert "5.6" not in caplog.text  # no coordinates in the log


def test_off_switch_and_slow_vehicles():
    assert routing.route_for_leg("d", SHOP, HOME)["source"] == "straight"
    walking = routing.straight(SHOP, HOME, "on_foot")
    assert walking["duration_s"] == pytest.approx(walking["distance_m"] / (5 / 3.6), abs=2)


def test_only_coordinates_are_sent(monkeypatch):
    sent = {}

    class Reply:
        status_code = 400

    def fake(url, **kwargs):
        sent.update(url=url, **kwargs)
        return Reply()

    monkeypatch.setattr(routing.requests, "get", fake)
    assert routing._get("http://r", SHOP, HOME) == {"code": "NoRoute"}
    assert sent["url"] == "http://r/route/v1/driving/-0.187000,5.603700;-0.155000,5.640000"
    assert sent["params"] == {"overview": "full", "geometries": "geojson", "steps": "true"}
    assert set(sent["headers"]) == {"User-Agent"} and sent["timeout"] == 3.0


@pytest.mark.parametrize(
    ("maneuver", "name", "words"),
    [
        ({"type": "turn", "modifier": "left"}, "Oxford Street", "Turn left onto Oxford Street"),
        ({"type": "turn", "modifier": "slight right"}, None, "Bear right"),
        ({"type": "turn", "modifier": "uturn"}, None, "Make a U-turn"),
        ({"type": "depart", "bearing_after": 271}, None, "Head west"),
        ({"type": "roundabout", "exit": 2, "modifier": "right"}, "Ring Road", "At the roundabout, take the 2nd exit onto Ring Road"),
        ({"type": "rotary", "exit": 11}, None, "At the roundabout, take the 11th exit"),
        ({"type": "fork", "modifier": "slight left"}, "N1", "Keep left at the fork onto N1"),
        ({"type": "end of road", "modifier": "right"}, "High Street", "At the end of the road, turn right onto High Street"),
        ({"type": "off ramp", "modifier": "right"}, None, "Take the exit on the right"),
        ({"type": "new name", "modifier": "straight"}, "Liberation Road", "Continue onto Liberation Road"),
        ({"type": "arrive"}, None, "You've arrived"),
        ({"type": "something new"}, None, "Continue straight"),
    ],
)
def test_instructions_read_as_sentences(maneuver, name, words):
    assert routing.instruction(maneuver, name) == words


def test_leaving_a_roundabout_joins_the_step_that_entered_it():
    body = _osrm([SHOP, CORNER, HOME])
    body["routes"][0]["legs"][0]["steps"][1]["maneuver"]["type"] = "exit roundabout"
    road = routing._parse(body)
    assert [s["type"] for s in road.steps] == ["depart", "arrive"]
    assert road.steps[0]["distance_m"] == pytest.approx(road.distance_m, abs=2)


# --------------------------------------------------------------------------
# Busy areas
# --------------------------------------------------------------------------


def test_busy_areas_come_from_shops_and_need_enough_of_them(db, make_order, make_rider, make_vendor, client_as):
    db.query(Delivery).update({"status": "cancelled"})
    user, _ = make_rider()
    _, busy = make_vendor(lat=5.5560, lng=-0.1820)
    busy.city = "Osu"
    _, quiet = make_vendor(lat=5.6400, lng=-0.1550)

    def add(store, n, **extra):
        for _ in range(n):
            db.add(
                Delivery(
                    order_id=make_order().id, vendor_id=store.id, pickup_latitude=store.latitude,
                    pickup_longitude=store.longitude, dropoff_latitude=6.6885, dropoff_longitude=-1.6244,
                    **{"status": "delivered", **extra},
                )
            )
        db.flush()

    get = lambda: client_as(user).get("/api/courier/busy-areas").json()  # noqa: E731
    add(busy, 6)
    assert get() == []
    add(quiet, 3)
    add(quiet, 9, status="cancelled")
    add(quiet, 9, created_at=datetime.now(UTC) - timedelta(days=30))
    add(quiet, 9, fleet="vendor")
    assert get() == []
    add(busy, 3)
    areas = get()
    assert [(a["label"], a["level"]) for a in areas] == [("Osu", 3), ("Accra", 2)]
    assert abs(areas[0]["latitude"] - 5.5560) < 0.006 and abs(areas[0]["longitude"] + 0.1820) < 0.006
    assert client_as(busy and make_vendor()[0]).get("/api/courier/busy-areas").status_code == 403


# --------------------------------------------------------------------------
# Ratings
# --------------------------------------------------------------------------


def _rate(client_as, db, order, stars):
    from app.models import User

    response = client_as(db.get(User, order.user_id)).patch(
        f"/api/orders/{order.id}/delivery-rating", json={"rating": stars}
    )
    assert response.status_code == 200, response.text


def _delivered_order(db, make_paid_order, vendor_user, store, courier, **delivery):
    from app.services.order_package_service import ensure_packages

    order = make_paid_order(vendor_user, store)
    ensure_packages(db, order)
    order.status = "delivered"
    db.add(Delivery(order_id=order.id, vendor_id=store.id, courier_id=courier.id,
                    **{"status": "delivered", **delivery}))
    db.flush()
    return order


def test_rating_reaches_the_rider_as_an_average_and_can_be_changed(db, make_vendor, make_paid_order, make_rider, client_as):
    vendor_user, store = make_vendor()
    _, rider = make_rider()
    a, b, c = (_delivered_order(db, make_paid_order, vendor_user, store, rider) for _ in range(3))
    # An earlier failed run on the same order by someone else changes nothing.
    _, other = make_rider()
    db.add(Delivery(order_id=a.id, vendor_id=store.id, courier_id=other.id, status="returned"))
    _rate(client_as, db, a, 5)
    db.refresh(rider)
    assert rider.rating == 5
    _rate(client_as, db, b, 4)
    _rate(client_as, db, c, 4)
    db.refresh(rider)
    assert rider.rating == 4.33
    _rate(client_as, db, a, 1)
    db.refresh(rider)
    db.refresh(other)
    assert rider.rating == 3 and other.rating is None


def test_a_mixed_order_rates_nobody_and_one_order_counts_once(db, make_vendor, make_paid_order, make_rider, client_as):
    vendor_user, store = make_vendor()
    second_user, second = make_vendor()
    _, rider = make_rider()

    def two_shop_order(second_courier):
        order = _delivered_order(db, make_paid_order, vendor_user, store, rider)
        db.add(OrderPackage(order_id=order.id, vendor_user_id=second_user.id, store_id=second.id,
                            package_number=2, vendor_status="delivered", delivery_status="delivered"))
        if second_courier:
            db.add(Delivery(order_id=order.id, vendor_id=second.id, courier_id=second_courier.id, status="delivered"))
        db.flush()
        return order

    _rate(client_as, db, two_shop_order(None), 1)  # the other shop brought its own
    db.refresh(rider)
    assert rider.rating is None
    _rate(client_as, db, two_shop_order(rider), 2)  # both by this rider
    single = _delivered_order(db, make_paid_order, vendor_user, store, rider)
    _rate(client_as, db, single, 5)
    db.refresh(rider)
    assert rider.rating == 3.5


# --------------------------------------------------------------------------
# Returns
# --------------------------------------------------------------------------


def _fail(db, r, client_as):
    _verify_pickup(db, r)
    return _go(client_as(r.rider_user), r, "fail-delivery", reason="No answer")


def test_a_failed_delivery_goes_back_and_the_shop_confirms_it(db, live, client_as):
    body = _fail(db, live, client_as)
    assert body["status"] == "return_required" and body["allowed_intents"] == ["start_return"]
    assert body["failure_reason"] == "No answer"
    db.refresh(live.order)
    assert live.order.tracking_eta == "Going back to the shop"  # not "with your rider"
    rider, shop = client_as(live.rider_user), live.vendor_user
    assert _go(rider, live, "start-return")["status"] == "returning_to_vendor"
    # The rider can't finish it themselves.
    assert rider.post(f"/api/courier/deliveries/{live.delivery.id}/complete-return").status_code == 404

    url = f"/api/vendor/orders/{live.order.id}/confirm-return"
    response = client_as(shop).post(url)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == str(live.order.id)
    assert body["delivery"]["status"] == "returned" and body["delivery_status"] == "rescheduled"
    db.refresh(live.delivery)
    db.refresh(live.package)
    assert live.delivery.returned_at is not None
    assert live.package.auto_release_at is None  # it is on the shelf; it can't deliver itself

    # A repeat after a lost reply changes nothing and tells nobody twice.
    assert client_as(shop).post(url).status_code == 200
    assert len(_told(db, live.rider_user.id, kind="courier_return_confirmed")) == 1
    assert db.scalar(
        select(func.count(DeliveryEvent.id)).where(
            DeliveryEvent.delivery_id == live.delivery.id, DeliveryEvent.event == "complete_return"
        )
    ) == 1
    # The rider is free, and the shop can send it out again. A test is one
    # transaction, where now() never moves, so the first run is aged by hand.
    live.delivery.created_at -= timedelta(minutes=30)
    db.flush()
    assert client_as(live.rider_user).get("/api/courier/deliveries/active").json() is None
    again = client_as(shop).post(f"/api/vendor/orders/{live.order.id}/request-courier").json()
    assert again["status"] == "offered" and again["delivery_id"] != str(live.delivery.id)
    assert client_as(shop).post(url).status_code == 409


def test_confirming_works_before_start_return_and_for_deliveries_already_stuck(db, live, client_as):
    _fail(db, live, client_as)
    live.delivery.status = "delivery_failed"  # how they ended before
    db.flush()
    body = client_as(live.vendor_user).post(f"/api/vendor/orders/{live.order.id}/confirm-return").json()
    assert body["delivery"]["status"] == "returned"


def test_nothing_to_confirm_while_it_is_still_going_out(db, live, client_as):
    url = f"/api/vendor/orders/{live.order.id}/confirm-return"
    assert client_as(live.vendor_user).post(url).status_code == 409
    _verify_pickup(db, live)
    assert client_as(live.vendor_user).post(url).status_code == 409


def test_admin_confirms_a_return_with_the_right_permission(db, live, client_as, rbac_admin):
    _fail(db, live, client_as)
    url = f"/api/admin/delivery/deliveries/{live.delivery.id}"
    assert client_as(rbac_admin({"dashboard.view", "delivery.view"})).post(f"{url}/confirm-return").status_code == 403
    desk = client_as(rbac_admin(DISPATCHER))
    assert "confirm_return" in desk.get(url).json()["allowed_actions"]
    done = desk.post(f"{url}/confirm-return", json={"note": "Shop phoned"})
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "returned" and "confirm_return" not in done.json()["allowed_actions"]
    assert any(e["kind"] == "complete_return" and e["note"] == "Shop phoned" for e in done.json()["events"])


def test_a_package_coming_back_pays_the_shop_neither_by_confirming_nor_by_waiting(db, live, client_as):
    from app.services.delivery_lifecycle_service import auto_release_package, confirm_delivery_by_customer

    _fail(db, live, client_as)
    db.refresh(live.package)
    assert live.package.auto_release_at is None

    def try_both():
        with pytest.raises(HTTPException) as refused:
            confirm_delivery_by_customer(db, _shopper(db, live), str(live.order.id))
        assert "taking it back" in refused.value.detail
        # Even with a clock left over from before this rule.
        live.package.auto_release_at = datetime.now(UTC) - timedelta(minutes=1)
        db.flush()
        auto_release_package(db, live.order.id, live.package.id)
        db.refresh(live.package)
        assert live.package.delivery_status == "out_for_delivery"

    try_both()
    _go(client_as(live.rider_user), live, "start-return")
    try_both()


def test_silence_does_not_complete_a_delivery_nobody_answered(db, live, client_as):
    from app.services.delivery_lifecycle_service import auto_release_package, confirm_delivery_by_customer

    _verify_pickup(db, live)
    rider = client_as(live.rider_user)
    _go(rider, live, "arrive-at-customer")
    _go(rider, live, "report-customer-unavailable", reason="customer_unavailable")
    live.package.auto_release_at = datetime.now(UTC) - timedelta(minutes=1)
    db.flush()
    auto_release_package(db, live.order.id, live.package.id)
    db.refresh(live.package)
    assert live.package.delivery_status == "out_for_delivery"
    # They came down after all: the shopper can still say so.
    confirm_delivery_by_customer(db, _shopper(db, live), str(live.order.id))
    db.refresh(live.package)
    assert live.package.delivery_status == "delivered"


def test_a_reported_problem_does_not_keep_a_returned_package_off_the_shelf(db, live, client_as):
    _fail(db, live, client_as)
    live.package.delivery_status = "customer_problem"
    db.flush()
    _confirm_return(live, client_as)
    db.refresh(live.package)
    assert live.package.delivery_status == "rescheduled"


def _confirm_return(r, client_as):
    response = client_as(r.vendor_user).post(f"/api/vendor/orders/{r.order.id}/confirm-return")
    assert response.status_code == 200, response.text


def _missed(db, r, client_as, *, reason="customer_unavailable", back=True):
    """The rider reached the door, gave up for this reason and brought it back."""
    _verify_pickup(db, r)
    rider = client_as(r.rider_user)
    _ping(rider, HOME)
    _go(rider, r, "arrive-at-customer")
    body = _go(rider, r, "fail-delivery", reason=reason)
    if back:
        _confirm_return(r, client_as)
        db.refresh(r.package)
        db.refresh(r.order)
    return body


def _wallet(db, courier):
    from app.models import CourierWallet

    wallet = db.scalar(select(CourierWallet).where(CourierWallet.courier_id == courier.id))
    return float(wallet.available_balance) if wallet else 0.0


def test_a_trip_the_customer_missed_pays_half_once_it_is_back(db, live, client_as):
    live.delivery.rider_pay_amount = 15
    db.flush()
    body = _missed(db, live, client_as, back=False)
    assert float(body["failed_trip_pay"]) == 7.5
    assert _wallet(db, live.courier) == 0  # not before the shop has it
    _confirm_return(live, client_as)
    _confirm_return(live, client_as)
    assert _wallet(db, live.courier) == 7.5
    assert "7.50" in _told(db, live.rider_user.id, kind="courier_return_confirmed")[0].body

    today = client_as(live.rider_user).get("/api/courier/home").json()["today"]
    assert float(today["earnings"]) == 7.5 and today["deliveries"] == 0


@pytest.mark.parametrize("why", ["damaged", "never_arrived", "shop_rider"])
def test_no_pay_for_a_trip_that_failed_otherwise(db, live, client_as, why):
    live.delivery.rider_pay_amount = 15
    if why == "shop_rider":
        live.delivery.fleet = "vendor"
    db.flush()
    if why == "never_arrived":
        _verify_pickup(db, live)
        body = _go(client_as(live.rider_user), live, "fail-delivery", reason="customer_unavailable")
        _confirm_return(live, client_as)
    else:
        body = _missed(db, live, client_as, reason="package_damaged" if why == "damaged" else "customer_unavailable")
    assert body["failed_trip_pay"] is None
    assert _wallet(db, live.courier) == 0


@pytest.mark.parametrize("who", ["shopper", "shop"])
@pytest.mark.parametrize("reason", ["customer_unavailable", "package_damaged"])
def test_a_returned_order_can_be_cancelled_and_refunded(db, live, client_as, who, reason):
    from app.models import OrderRefund, Product

    live.package.delivery_fee = live.order.shipping_amount = 19
    item = live.order.items[0]
    if live.order.inventory_state is None:
        live.order.inventory_state = "held"
    product = db.get(Product, item.product_id) if item.product_id else None
    before = product.stock if product else None

    def cancel():
        if who == "shopper":
            return client_as(_shopper(db, live)).post(
                f"/api/orders/{live.order.id}/cancellation-request", json={"reason_code": "changed_my_mind"}
            )
        return client_as(live.vendor_user).patch(f"/api/vendor/orders/{live.order.id}/status", json={"status": "cancelled"})

    _missed(db, live, client_as, reason=reason, back=False)
    assert cancel().status_code in (400, 409)  # still with the rider
    _confirm_return(live, client_as)
    done = cancel()
    assert done.status_code == 200, done.text
    db.refresh(live.order)
    db.refresh(live.package)
    assert live.order.status == "cancelled" and live.package.vendor_status == "cancelled"

    refund = db.scalar(select(OrderRefund).where(OrderRefund.order_id == live.order.id))
    # The trip was made and the customer missed it, so its fee is kept; not when the rider's side failed.
    assert float(refund.delivery_amount) == (0 if reason == "customer_unavailable" else 19)
    if product:
        db.refresh(product)
        assert product.stock == before + (item.quantity if reason == "customer_unavailable" else 0)


def test_a_returned_order_sent_out_again_cannot_be_cancelled(db, live, client_as):
    _missed(db, live, client_as)
    sent = client_as(live.vendor_user).patch(
        f"/api/vendor/orders/{live.order.id}/status", json={"status": "out_for_delivery"}
    )
    assert sent.status_code == 200, sent.text
    refused = client_as(_shopper(db, live)).post(
        f"/api/orders/{live.order.id}/cancellation-request", json={"reason_code": "changed_my_mind"}
    )
    assert refused.status_code == 409


# --------------------------------------------------------------------------
# Messages
# --------------------------------------------------------------------------


def test_everyone_hears_each_step_once(db, live, client_as):
    buyer, shop, rider = live.order.user_id, live.vendor_user.id, client_as(live.rider_user)
    assert len(_told(db, buyer, kind="delivery_rider_assigned")) == 1
    assert len(_told(db, shop, title="A rider is on the way")) == 1

    _go(rider, live, "arrive-at-pickup")
    assert len(_told(db, shop, title="Your rider is here")) == 1
    _verify_pickup(db, live)
    assert len(_told(db, buyer, kind="delivery_code")) == 1

    _ping(rider, (5.6200, -0.1700))
    assert not _told(db, buyer, kind="delivery_rider_nearby")
    _ping(rider, (5.6390, -0.1560), accuracy=900)
    assert not _told(db, buyer, kind="delivery_rider_nearby")
    for _ in range(3):
        _ping(rider, (5.6390, -0.1560), accuracy=10)
    assert len(_told(db, buyer, kind="delivery_rider_nearby")) == 1

    _go(rider, live, "arrive-at-customer")
    assert len(_told(db, buyer, kind="delivery_rider_arrived")) == 1
    _go(rider, live, "report-customer-unavailable")
    assert len(_told(db, buyer, kind="delivery_customer_unavailable")) == 1
    _go(rider, live, "fail-delivery", reason="No answer")
    assert len(_told(db, buyer, kind="delivery_failed")) == 1
    assert len(_told(db, shop, title="A package is coming back")) == 1

    # Only the shopper's own code message carries a code.
    for event in db.scalars(select(NotificationEvent).where(NotificationEvent.kind != "delivery_code")).all():
        assert SENTINEL not in event.body


def test_typing_the_code_at_once_does_not_also_say_arrived(db, live):
    _verify_pickup(db, live)
    _verify_dropoff(db, live)
    assert not _told(db, live.order.user_id, kind="delivery_rider_arrived")
    assert len(_told(db, live.order.user_id, kind="order_delivered")) == 1


def test_admin_assigning_tells_the_shop_and_the_shopper(db, make_vendor, make_paid_order, make_rider, client_as, rbac_admin):
    vendor_user, store = make_vendor(mode="odos")
    order = make_paid_order(vendor_user, store)
    _, delivery = _ready(db, order, vendor_user)
    _, courier = make_rider()
    done = client_as(rbac_admin(DISPATCHER)).post(
        f"/api/admin/delivery/deliveries/{delivery.id}/assign", json={"courier_id": str(courier.id)}
    )
    assert done.status_code == 200, done.text
    assert len(_told(db, vendor_user.id, title="A rider is on the way")) == 1
    assert len(_told(db, order.user_id, kind="delivery_rider_assigned")) == 1


def test_an_unanswered_offer_is_asked_again_without_ringing_or_asking_who_declined(
    db, make_vendor, make_paid_order, make_rider, client_as
):
    from app.services.delivery_dispatch_service import expire_stale_offers
    from app.services.delivery_realtime import _outbox

    vendor_user, store = make_vendor(mode="odos")
    offer, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    assert 50 <= (offer.sla_deadline - datetime.now(UTC)).total_seconds() <= 60
    no, _ = make_rider()
    maybe, _ = make_rider()
    assert client_as(no).post(f"/api/courier/offers/{offer.id}/decline").status_code == 200

    offer.sla_deadline = datetime.now(UTC) - timedelta(seconds=1)
    db.flush()
    assert client_as(maybe).get("/api/courier/pool").json() == []
    _outbox(db).clear()
    assert expire_stale_offers(db) == 0
    assert _outbox(db) == [("offered", offer.id, True, None)]
    db.refresh(offer)
    assert (offer.status, delivery.status) == ("open", "offered")
    assert [o["id"] for o in client_as(maybe).get("/api/courier/pool").json()] == [str(offer.id)]
    assert client_as(no).get("/api/courier/pool").json() == []


def test_an_offer_nobody_took_is_told_to_the_shop_and_dispatch(db, make_vendor, make_paid_order, rbac_admin):
    from app.services.delivery_dispatch_service import expire_stale_offers

    dispatcher = rbac_admin(DISPATCHER)
    vendor_user, store = make_vendor(mode="odos")
    offer, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    expire_stale_offers(db, now=offer.created_at + timedelta(minutes=16))
    expire_stale_offers(db, now=offer.created_at + timedelta(minutes=17))
    assert delivery.status == "pending_assignment"
    assert len(_told(db, vendor_user.id, title="No rider has taken this order")) == 1
    assert len(_told(db, dispatcher.id, kind="delivery_unclaimed")) == 1


# --------------------------------------------------------------------------
# No dead ends
# --------------------------------------------------------------------------


def test_every_state_can_reach_an_end():
    """From each status some allowed move leads towards a finished one."""
    from app.models import TERMINAL_STATUSES
    from app.services.delivery_state_machine import TRANSITIONS

    # Nothing in the app makes the `dispute` move, so it can't be the way out.
    reachable = {i: rule for i, rule in TRANSITIONS.items() if i != "dispute"}
    done = set(TERMINAL_STATUSES)
    while True:
        more = {s for sources, to in reachable.values() if to in done for s in sources} - done
        if not more:
            break
        done |= more
    assert {s.value for s in DeliveryStatus} == done


def test_the_order_page_and_the_live_map_agree_on_the_eta(db, live, client_as):
    _verify_pickup(db, live)
    _ping(client_as(live.rider_user), SHOP)
    track = _track(client_as, db, live)
    page = client_as(_shopper(db, live)).get(f"/api/orders/{live.order.id}").json()
    assert page["packages"][0]["delivery"]["eta_minutes"] == track["eta_minutes"]
    assert track["eta_minutes"] is not None


def test_a_stale_tap_cannot_undo_a_confirmed_return(db, live, client_as):
    _fail(db, live, client_as)
    client_as(live.vendor_user).post(f"/api/vendor/orders/{live.order.id}/confirm-return")
    with pytest.raises(HTTPException) as refused:
        from app.controllers.courier_controller import advance_delivery

        advance_delivery(db, live.rider_user, live.delivery.id, "start_return")
    assert refused.value.status_code == 409


def test_a_rider_who_has_no_shop_still_sees_their_withdrawals(db, make_user):
    """Withdrawal kinds are shared with shops, whose news is hidden from
    everyone who isn't an approved vendor."""
    from app.controllers.notification_controller import (
        _count_notification_events,
        _notification_events_query,
        create_notification_event,
    )

    user = make_user()
    for title, route_type in (("Rider withdrawal", "courier_earnings"), ("Shop withdrawal", "vendor_wallet")):
        create_notification_event(
            db, user, kind="withdrawal_updated", title=title, body="Paid.", icon="cash-outline", route_type=route_type
        )
    db.flush()
    seen = [e.title for e in db.scalars(_notification_events_query(user)).all()]
    assert seen == ["Rider withdrawal"]
    assert _count_notification_events(db, user, visible_only=True) == 1


# --------------------------------------------------------------------------
# The shop sends it out itself
# --------------------------------------------------------------------------


def test_a_shop_dispatching_itself_withdraws_an_offer_nobody_took(
    db, make_vendor, make_paid_order, make_rider, client_as, dispatch_on
):
    from app.services.order_package_service import ensure_packages

    _zone(db)
    vendor_user, store = make_vendor(mode="odos")
    order = make_paid_order(vendor_user, store)
    ensure_packages(db, order)[0].vendor_status = "ready"
    _ready(db, order, vendor_user)
    rider_user, _ = make_rider(online=True)
    offer = client_as(rider_user).get("/api/courier/pool").json()[0]

    sent = client_as(vendor_user).patch(f"/api/vendor/orders/{order.id}/status", json={"status": "out_for_delivery"})
    assert sent.status_code == 200, sent.text
    rider = client_as(rider_user)
    assert rider.get("/api/courier/pool").json() == []
    assert rider.post(f"/api/courier/pool/{offer['id']}/claim").status_code == 409
    delivery = db.scalar(select(Delivery).where(Delivery.order_id == order.id))
    db.refresh(delivery)
    assert delivery.status == DeliveryStatus.CANCELLED.value


def test_a_shop_cannot_dispatch_what_a_rider_is_collecting(db, live, client_as):
    live.package.vendor_status = "ready"
    db.flush()
    refused = client_as(live.vendor_user).patch(
        f"/api/vendor/orders/{live.order.id}/status", json={"status": "out_for_delivery"}
    )
    assert refused.status_code == 409 and "rider is collecting" in refused.json()["detail"]
    db.refresh(live.delivery)
    assert live.delivery.courier_id is not None


def test_the_shop_is_only_reminded_while_it_is_holding_the_order_up():
    from types import SimpleNamespace as N

    from app.services.vendor_order_reminder_service import _waits_on_the_shop

    waits = lambda status, delivery=None, fleet="odos": _waits_on_the_shop(  # noqa: E731
        N(status=status, cancellation_status="none", delivery=N(status=delivery, fleet=fleet) if delivery else None)
    )
    assert waits("pending") and waits("ready") and waits("ready", "offered", "vendor") and waits("ready", "cancelled")
    assert not waits("ready", "offered"), "ODOS is the one finding a rider"
    assert not waits("ready", "accepted") and not waits("ready", "arrived_at_pickup")
    assert not waits("out_for_delivery", "en_route_to_customer") and not waits("delivered")


def test_the_shop_hears_that_it_was_delivered(db, live):
    _verify_pickup(db, live)
    _verify_dropoff(db, live)
    assert len(_told(db, live.vendor_user.id, title="Delivered")) == 1


def test_a_rider_who_hands_it_back_is_not_offered_it_again(db, live, make_rider, client_as):
    from app.controllers.courier_controller import list_delivery_pool
    from app.services.delivery_realtime import _refused_by
    from tests.test_delivery_stage1 import _open_offer

    other_user, _ = make_rider(name="Esi Owusu")
    _go(client_as(live.rider_user), live, "release", reason="package_damaged", note="Box is torn")
    offer = _open_offer(db, live.delivery)

    assert offer.id not in [o.id for o in list_delivery_pool(db, live.rider_user)]
    assert offer.id in [o.id for o in list_delivery_pool(db, other_user)]
    assert _refused_by(db, offer) == {live.rider_user.id}

    told = _told(db, live.vendor_user.id, title="Package needs repacking")
    assert len(told) == 1 and "Box is torn" in told[0].body


def test_a_rider_on_the_way_is_alerted_when_the_order_is_cancelled(db, live):
    from app.services.delivery_realtime import _OUTBOX, resolve

    live.rider_user.expo_push_token, live.rider_user.allow_notifications = "ExponentPushToken[test]", True
    db.flush()
    db.info.pop(_OUTBOX, None)
    live.order.status = "cancelled"
    db.flush()

    _, pushes = resolve(db, db.info.pop(_OUTBOX))
    (push,) = [p for p in pushes if p["user_id"] == live.rider_user.id]
    assert push["title"] == "Delivery called off" and live.order.order_number in push["body"]
    assert push["data"]["routeTargetId"] == str(live.delivery.id)
    assert len(_told(db, live.rider_user.id, title="Delivery called off")) == 1


def test_a_returned_package_no_longer_counts_as_carried_by_odos(db, live, client_as):
    from app.services.delivery_settlement_service import odos_carried

    _fail(db, live, client_as)
    assert odos_carried(db, live.order, live.package) is True
    live.delivery.status = "returned"
    db.flush()
    assert odos_carried(db, live.order, live.package) is False


def test_another_shop_dispatching_leaves_this_shops_run_alone(db, live):
    from app.services.delivery_dispatch_service import active_delivery_for_order

    assert active_delivery_for_order(db, live.order.id, store_id=live.delivery.vendor_id).id == live.delivery.id
    assert active_delivery_for_order(db, live.order.id, store_id="st_someone_else") is None


def test_handing_back_also_hides_the_offer_when_the_round_widens(db, live, client_as):
    from app.controllers.courier_controller import list_delivery_pool
    from app.services.delivery_dispatch_service import open_offer

    _go(client_as(live.rider_user), live, "release")
    wider = open_offer(db, live.delivery, force_open_pool=True)
    assert wider.id not in [o.id for o in list_delivery_pool(db, live.rider_user)]
    asked_again = open_offer(db, live.delivery)
    assert asked_again.id in [o.id for o in list_delivery_pool(db, live.rider_user)]


def test_pushes_wait_for_the_commit(db, live, monkeypatch):
    from app.services import push_service
    from app.services.delivery_notifications import notify_user
    from app.services.delivery_realtime import _OUTBOX, resolve

    monkeypatch.setattr(push_service, "send_expo_push_notification", lambda **_: pytest.fail("sent before the commit"))
    live.rider_user.expo_push_token, live.rider_user.allow_notifications = "ExponentPushToken[test]", True
    db.info.pop(_OUTBOX, None)
    notify_user(db, live.rider_user, kind="courier_test", title="Hello", body="There")
    _, pushes = resolve(db, db.info.pop(_OUTBOX))
    assert [p["title"] for p in pushes] == ["Hello"]


def test_only_a_request_rings(monkeypatch):
    from app.services import push_service
    from app.services.delivery_realtime import _send_pushes

    sent = []
    monkeypatch.setattr(push_service, "send_expo_push_notification", lambda **job: sent.append(job))
    job = {"user_id": "u", "token": "ExponentPushToken[test]", "title": "New", "body": "Osu", "data": {}}
    _send_pushes([{**job, "rings": True}, job])
    assert (sent[0]["channel_id"], sent[0]["sound"]) == ("requests", "request.wav")
    assert "sound" not in sent[1]
