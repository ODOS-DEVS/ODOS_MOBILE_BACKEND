"""Finding a rider: who is asked first, how the search widens, and a shop or
ODOS choosing someone."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.services import rider_matching as matching
from app.services.delivery_dispatch_service import expire_stale_offers
from app.services.delivery_realtime import resolve
from app.services.order_package_service import ensure_packages
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    ACCRA,
    DISPATCHER,
    _open_offer,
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

pytestmark = requires_db

#: About a kilometre of latitude, straight.
KM = 1 / 111.2


@pytest.fixture
def near(db, make_rider):
    """A rider so many straight kilometres north of the shop."""

    def _make(km, *, vehicle="motorbike", age=0, **kwargs):
        user, courier = make_rider(**kwargs)
        courier.vehicle_type = vehicle
        courier.current_latitude, courier.current_longitude = ACCRA[0] + km * KM, ACCRA[1]
        courier.location_updated_at = datetime.now(UTC) - timedelta(minutes=age)
        user.expo_push_token = f"ExponentPushToken[{user.id}]"
        user.allow_notifications = True
        db.flush()
        return user, courier

    return _make


@pytest.fixture
def offered(db, make_vendor, make_paid_order):
    def _make(mode="odos", trip_km=None):
        vendor_user, store = make_vendor(mode=mode)
        order = make_paid_order(vendor_user, store)
        [package] = ensure_packages(db, order)
        package.vendor_status = "ready"
        offer, delivery = _ready(db, order, vendor_user)
        return vendor_user, order, offer, delivery

    return _make


def _pool(client_as, user):
    return client_as(user).get("/api/courier/pool").json()


def _expire(db, offer):
    offer.sla_deadline = datetime.now(UTC) - timedelta(seconds=1)
    db.flush()
    expire_stale_offers(db)
    db.refresh(offer)


def test_the_nearest_three_first_then_wider_then_everyone(db, near, make_rider, offered, client_as):
    close = [near(0.5), near(1), near(1.5)]
    fourth, further, unknown = near(2), near(4), make_rider()
    _, _, offer, _ = offered()
    assert offer.round == 1
    assert set(offer.invited_courier_ids) == {str(c.id) for _, c in close}
    assert _pool(client_as, close[0][0]) and not _pool(client_as, fourth[0])

    _expire(db, offer)
    assert offer.round == 2
    assert {str(fourth[1].id), str(further[1].id)} <= set(offer.invited_courier_ids)
    assert not _pool(client_as, unknown[0])

    _expire(db, offer)
    assert offer.invited_courier_ids is None
    assert _pool(client_as, unknown[0]) and _pool(client_as, close[0][0])


def test_only_newly_asked_riders_ring(db, near, offered):
    first, _ = near(0.5)
    second, _ = near(4)
    _, _, offer, _ = offered()
    messages, pushes = resolve(db, [("offered", offer.id, False, None)])
    assert [p["user_id"] for p in pushes] == [first.id]
    assert messages[0][0] == [str(first.id)]

    asked = list(offer.invited_courier_ids)
    _expire(db, offer)
    messages, pushes = resolve(db, [("offered", offer.id, True, asked)])
    assert [p["user_id"] for p in pushes] == [second.id]
    assert set(messages[0][0]) == {str(first.id), str(second.id)}


def test_a_quiet_area_asks_everyone_at_once(db, make_rider, offered, client_as):
    user, _ = make_rider()
    _, _, offer, _ = offered()
    assert offer.invited_courier_ids is None
    assert _pool(client_as, user)


def test_all_saying_no_widens_without_waiting(db, near, offered, client_as):
    only, _ = near(0.5)
    next_, _ = near(4)
    _, _, offer, _ = offered()
    assert client_as(only).post(f"/api/courier/offers/{offer.id}/decline").status_code == 200
    db.refresh(offer)
    assert offer.round == 2 and _pool(client_as, next_) and not _pool(client_as, only)


def test_a_rider_not_asked_yet_cannot_claim_by_id(near, offered, client_as):
    near(0.5)
    far, _ = near(5)
    _, _, offer, _ = offered()
    assert client_as(far).post(f"/api/courier/pool/{offer.id}/claim").status_code == 403


def test_ranked_by_minutes_not_distance_and_vehicle_must_suit(db, near, offered):
    walker = near(0.8, vehicle="on_foot")
    motorbike = near(2)
    _, _, _, delivery = offered()
    delivery.distance_km = 2.0
    assert [c.courier.id for c in matching.candidates(db, delivery)] == [motorbike[1].id, walker[1].id]
    delivery.distance_km = 6.0
    ranked = matching.candidates(db, delivery)
    assert ranked[-1].courier.id == walker[1].id and not ranked[-1].suited


def test_an_old_position_counts_for_nothing_and_a_blocked_rider_is_out(db, near, offered):
    _, stale = near(0.2, age=45)
    blocked, _ = near(0.3)
    blocked.is_active = False
    _, _, _, delivery = offered()
    found = matching.candidates(db, delivery)
    assert [(c.courier.id, c.minutes) for c in found] == [(stale.id, None)]


def test_shop_sees_minutes_never_positions(near, offered, make_rider, client_as, db):
    near(1, name="Kofi Mensah")
    vendor_user, order, _, _ = offered()
    body = client_as(vendor_user).get(f"/api/vendor/orders/{order.id}/riders").json()
    assert body["can_choose"] is True and body["own"] == []
    [rider] = body["odos"]
    assert rider["name"] == "Kofi M." and rider["minutes_away"] >= 1
    assert not {"latitude", "longitude", "distance_km", "phone_number"} & set(rider)


def test_shop_asks_one_odos_rider_and_the_search_goes_on_if_they_refuse(db, near, offered, client_as):
    nearest, _ = near(0.5)
    favourite, chosen = near(3)
    vendor_user, order, _, delivery = offered()
    asked = client_as(vendor_user).post(f"/api/vendor/orders/{order.id}/rider", json={"courier_id": str(chosen.id)})
    assert asked.status_code == 200, asked.text
    assert asked.json()["result"] == "asked"
    offer = _open_offer(db, delivery)
    assert offer.invited_courier_ids == [str(chosen.id)] and offer.requested_by == "shop"
    assert not _pool(client_as, nearest)
    client_as(favourite).post(f"/api/courier/offers/{offer.id}/decline")
    assert _pool(client_as, nearest)


def test_shop_gives_an_order_to_its_own_rider(db, make_vendor, make_paid_order, make_rider, client_as):
    vendor_user, store = make_vendor(mode="own")
    order = make_paid_order(vendor_user, store)
    [package] = ensure_packages(db, order)
    rider, courier = make_rider(vendor_id=store.id)
    _, other_shops = make_rider(vendor_id=make_vendor()[1].id)
    shop = client_as(vendor_user)
    url = f"/api/vendor/orders/{order.id}/rider"
    assert shop.post(url, json={"courier_id": str(courier.id)}).status_code == 409  # not packed
    package.vendor_status = order.vendor_status = "ready"
    db.flush()
    assert shop.post(url, json={"courier_id": str(other_shops.id)}).status_code == 404
    done = shop.post(url, json={"courier_id": str(courier.id)})
    assert done.status_code == 200, done.text
    assert done.json()["result"] == "assigned" and done.json()["status"] == "accepted"
    assert shop.post(url, json={"courier_id": str(courier.id)}).status_code == 409  # already has one
    assert client_as(rider).get("/api/courier/deliveries/active").json()["order_id"] == str(order.id)


def test_another_shop_cannot_look_or_choose(make_vendor, near, offered, client_as):
    _, courier = near(1)
    _, order, _, _ = offered()
    stranger, _ = make_vendor()
    client = client_as(stranger)
    assert client.get(f"/api/vendor/orders/{order.id}/riders").status_code == 404
    assert client.post(f"/api/vendor/orders/{order.id}/rider", json={"courier_id": str(courier.id)}).status_code == 404


def test_shop_changes_a_rider_who_has_not_collected(db, near, offered, client_as):
    slow, _ = near(0.5)
    other, _ = near(1)
    vendor_user, order, offer, delivery = offered()
    assert client_as(slow).post(f"/api/courier/pool/{offer.id}/claim").status_code == 200
    changed = client_as(vendor_user).post(
        f"/api/vendor/orders/{order.id}/change-rider", json={"reason": "Never came"}
    )
    assert changed.status_code == 200, changed.text
    db.refresh(delivery)
    assert delivery.courier_id is None and delivery.status == "offered"
    assert _pool(client_as, other) and not _pool(client_as, slow)
    delivery.status = "picked_up"
    db.flush()
    assert client_as(vendor_user).post(
        f"/api/vendor/orders/{order.id}/change-rider", json={"reason": "Never came"}
    ).status_code == 409


def test_admin_sees_the_quickest_rider_recommended(near, offered, client_as, rbac_admin):
    near(3)
    _, best = near(1)
    _, _, _, delivery = offered()
    items = client_as(rbac_admin(DISPATCHER)).get(
        f"/api/admin/delivery/deliveries/{delivery.id}/candidates"
    ).json()["items"]
    assert [i["courier_id"] for i in items if i["recommended"]] == [str(best.id)]
    assert items[0]["courier_id"] == str(best.id) and items[0]["minutes_away"] < items[1]["minutes_away"]


def test_position_kept_while_online_and_forgotten_when_off_duty(db, make_rider, client_as):
    user, courier = make_rider()
    client = client_as(user)
    assert client.patch("/api/courier/location", json={"latitude": 5.6, "longitude": -0.18}).status_code == 204
    db.refresh(courier)
    assert courier.current_latitude == 5.6
    client.patch("/api/courier/status", json={"is_online": False})
    db.refresh(courier)
    assert courier.current_latitude is None and courier.location_updated_at is None
    assert client.patch("/api/courier/location", json={"latitude": 5.6, "longitude": -0.18}).status_code == 409
