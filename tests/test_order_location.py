"""The map pin on an order: taken at checkout, or added by the shopper later."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from app.models import Delivery, DeliveryStatus, NotificationEvent, User
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    _ready,
    _zone,
    clean_zones,
    client_as,
    dispatch_on,
    make_paid_order,
    make_rider,
    make_vendor,
)
from tests.test_delivery_stage2 import _verify_pickup, run, sentinel_codes  # noqa: F401  (fixtures)
from tests.test_same_day_area_is_exact import _order as checkout

HOME = {"latitude": 5.6400, "longitude": -0.1550}
ELSEWHERE = {"latitude": 5.7000, "longitude": -0.1000}


def _pin(client_as, db, order, body=HOME, user=None):
    user = user or db.get(User, order.user_id)
    return client_as(user).put(f"/api/orders/{order.id}/location", json=body)


def _now(db, delivery) -> Delivery:
    db.expire_all()
    return db.get(Delivery, delivery.id)


# --------------------------------------------------------------------------
# At checkout
# --------------------------------------------------------------------------


def test_checkout_takes_a_pin_and_does_without_one():
    pinned = checkout(address_latitude=5.64, address_longitude=-0.155)
    assert (pinned.address_latitude, pinned.address_longitude) == (5.64, -0.155)
    assert checkout().address_latitude is None


@pytest.mark.parametrize(
    "pin",
    [
        {"address_latitude": 5.64},
        {"address_longitude": -0.155},
        {"address_latitude": 51.5, "address_longitude": -0.12},
        {"address_latitude": float("nan"), "address_longitude": -0.155},
    ],
)
def test_checkout_refuses_half_a_pin_or_one_abroad(pin):
    with pytest.raises(ValidationError):
        checkout(**pin)


@requires_db
def test_the_checkout_pin_beats_the_saved_address(db, make_vendor, make_paid_order):
    from app.models.account import SavedAddress
    from app.services.delivery_zone_service import dropoff_pin_for_order

    order = make_paid_order(*make_vendor(mode="odos"))
    db.add(
        SavedAddress(
            user_id=order.user_id, label="Home", full_name="Ama Buyer", phone="0201234567",
            street=order.address_street, city=order.address_city, region=order.address_region,
            latitude=ELSEWHERE["latitude"], longitude=ELSEWHERE["longitude"],
        )
    )
    order.address_latitude, order.address_longitude = HOME["latitude"], HOME["longitude"]
    db.flush()
    assert dropoff_pin_for_order(db, order) == (HOME["latitude"], HOME["longitude"])


# --------------------------------------------------------------------------
# Afterwards
# --------------------------------------------------------------------------


@requires_db
def test_a_pin_added_mid_delivery_reaches_the_rider_and_leaves_their_pay(db, run, client_as):
    r = run()
    r.delivery.status = DeliveryStatus.PICKUP_VERIFICATION.value
    db.flush()
    _verify_pickup(db, r)
    agreed = r.delivery.rider_pay_amount
    assert r.delivery.dropoff_latitude is None

    answer = _pin(client_as, db, r.order)
    assert answer.status_code == 200, answer.text
    assert answer.json()["has_map_pin"] is True

    delivery = _now(db, r.delivery)
    assert (delivery.dropoff_latitude, delivery.dropoff_longitude) == (HOME["latitude"], HOME["longitude"])
    assert delivery.rider_pay_amount == agreed
    seen = client_as(r.rider_user).get("/api/courier/deliveries/active").json()
    assert seen["dropoff_latitude"] == HOME["latitude"]
    [told] = db.scalars(select(NotificationEvent).filter_by(user_id=r.rider_user.id, kind="courier_delivery_pinned")).all()
    assert r.order.address_street not in told.body


@requires_db
def test_the_rider_s_open_map_hears_about_it(db, run, client_as, monkeypatch):
    from app.services import order_location_service as service

    heard = []
    monkeypatch.setattr(service, "queue_status_changed", lambda _db, d, was, now: heard.append((d.id, was, now)))
    r = run()
    assert _pin(client_as, db, r.order).status_code == 200
    # Before pickup the customer's address, and so its pin, is not shown to the rider.
    assert heard == []
    assert client_as(r.rider_user).get("/api/courier/deliveries/active").json()["dropoff_latitude"] is None

    r.delivery.status = DeliveryStatus.PICKED_UP.value
    r.delivery.dropoff_latitude = r.delivery.dropoff_longitude = None
    db.flush()
    assert _pin(client_as, db, r.order).status_code == 200
    assert heard == [(r.delivery.id, "picked_up", "picked_up")]


@requires_db
def test_a_rider_can_t_be_sent_somewhere_else(db, run, client_as):
    r = run()
    assert _pin(client_as, db, r.order).status_code == 200
    moved = _pin(client_as, db, r.order, ELSEWHERE)
    assert moved.status_code == 409
    assert "Call them" in moved.json()["detail"]
    assert _now(db, r.delivery).dropoff_latitude == HOME["latitude"]


@requires_db
def test_before_a_rider_takes_it_the_pin_can_move_and_sets_the_pay(db, make_vendor, make_paid_order, client_as):
    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    order = make_paid_order(vendor_user, store)
    _offer, delivery = _ready(db, order, vendor_user)
    minimum = delivery.rider_pay_amount
    assert delivery.distance_km is None

    assert _pin(client_as, db, order, ELSEWHERE).status_code == 200
    far = _now(db, delivery)
    assert far.distance_km > 0 and far.rider_pay_amount > minimum
    far_pay = far.rider_pay_amount
    assert _pin(client_as, db, order, HOME).status_code == 200
    assert _now(db, delivery).rider_pay_amount < far_pay


@requires_db
def test_before_dispatch_the_delivery_starts_with_the_pin(db, make_vendor, make_paid_order, client_as):
    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    order = make_paid_order(vendor_user, store)
    assert _pin(client_as, db, order).status_code == 200
    _offer, delivery = _ready(db, order, vendor_user)
    assert delivery.dropoff_latitude == HOME["latitude"]


@requires_db
def test_only_the_shopper_and_only_while_it_matters(db, run, make_user, client_as):
    r = run()
    for other in (make_user(), r.vendor_user, r.rider_user):
        assert _pin(client_as, db, r.order, user=other).status_code == 404
    assert _pin(client_as, db, r.order, {"latitude": 51.5, "longitude": -0.12}).status_code == 422
    assert _pin(client_as, db, r.order, {"latitude": 5.64}).status_code == 422
    r.order.status = "cancelled"
    db.flush()
    assert _pin(client_as, db, r.order).status_code == 409


@requires_db
def test_a_package_on_its_way_back_keeps_its_course(db, run, client_as):
    r = run()
    r.delivery.status = DeliveryStatus.RETURNING_TO_VENDOR.value
    db.flush()
    assert _pin(client_as, db, r.order).status_code == 200
    assert _now(db, r.delivery).dropoff_latitude is None
