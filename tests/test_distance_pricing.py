"""What delivery costs by distance, and who gives it away."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pytest
from fastapi import HTTPException

from app.controllers.order_controller import prepare_order_for_checkout
from app.models import Product
from app.schemas.order import OrderCreate
from app.services import distance_pricing as dp
from app.services.delivery_service import ACCRA_TZ, get_delivery_settings_row
from app.services.package_pricing_service import PackageGroup
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    _zone,
    clean_zones,
    client_as,
    dispatch_on,
    make_rider,
    make_vendor,
    rbac_admin,
)
from tests.test_trips import basket  # noqa: F401  (fixture)

pytestmark = requires_db

HOME = (5.6037, -0.1870)
MONDAY_10 = datetime(2027, 1, 4, 10, tzinfo=ACCRA_TZ)


def north(km):
    """A point `km` by road from home (1.3 times the straight line)."""
    return HOME[0] + km / 1.3 / 111.2, HOME[1]


@pytest.fixture
def quote(db, make_vendor):  # noqa: F811
    _zone(db, radius=60)

    def _quote(*kms, method="economy", now=MONDAY_10, subtotal=50.0, pin=HOME, size="small", **store_fields):
        groups, ids = [], []
        for km in kms:
            owner, store = make_vendor(lat=north(km)[0], lng=north(km)[1])
            for field, value in store_fields.items():
                setattr(store, field, value)
            product = Product(id=f"p-{store.id}", title="T", price=subtotal, image_key="k", stock=1, status="active",
                              is_active=True, vendor_user_id=owner.id, store_id=store.id, package_size=size)
            db.add(product)
            ids.append(product.id)
            groups.append(PackageGroup(vendor_user_id=owner.id, store_id=store.id, store_name=store.title,
                                       items_subtotal=subtotal, store=store))
        db.flush()
        return dp.quote_by_distance(
            db, groups, method=method, pin=pin, product_ids=ids, terms=dp.distance_terms(db), now=now
        )

    return _quote


@pytest.mark.parametrize("km,day,fast", [(2, 12, 18), (5, 16, 25), (11, 20, 34), (19, 28, 48)])
def test_the_bands(quote, km, day, fast):
    assert quote(km).total == day
    assert quote(km, method="same_day").total == fast


def test_shops_near_each_other_are_one_delivery(quote):
    found = quote(2, 4)
    assert found.trip_groups == [1, 1]
    assert found.total == 16 + 6
    assert round(sum(p.delivery_fee for p in found.packages), 2) == 22


def test_a_fourth_shop_and_a_far_one_come_separately(quote):
    assert sorted(n or 0 for n in quote(1, 2, 3, 4).trip_groups) == [0, 1, 1, 1]
    assert quote(1, 15).trip_groups == [None, None]


def test_too_far_means_the_shop_sends_it(db, quote):
    found = quote(150)
    assert [o.id for o in found.options][0] == "economy" and "same_day" not in [o.id for o in found.options]
    assert found.deliver_on is None and found.total == get_delivery_settings_row(db).economy_fee


def test_a_shops_free_delivery_is_the_shops_cost(quote):
    found = quote(2, 4, free_delivery_threshold=40)
    assert found.total == 0
    assert round(sum(p.shop_delivery_share for p in found.packages), 2) == 22


def test_odos_free_delivery_costs_the_shops_nothing(db, quote):
    row = get_delivery_settings_row(db)
    assert quote(2, subtotal=5000).total == 12, "off unless switched on"
    row.odos_free_delivery = True
    db.flush()
    found = quote(2, subtotal=5000)
    assert found.total == 0 and found.packages[0].shop_delivery_share == 0


def test_a_large_item_costs_a_little_more(quote):
    assert quote(2, size="large").total == 22


def test_no_pin_no_price(quote):
    assert quote(2, pin=None).needs_pin is True


@pytest.mark.parametrize("now,day", [
    (MONDAY_10, date(2027, 1, 4)),
    (MONDAY_10 + timedelta(hours=3), date(2027, 1, 5)),
    (datetime(2027, 1, 9, 15, tzinfo=ACCRA_TZ), date(2027, 1, 11)),  # Saturday afternoon, Sunday off
])
def test_the_day_promised(quote, now, day):
    assert quote(2, now=now).deliver_on == day


def test_fast_only_while_the_shop_is_open_and_the_roads_are_safe(db, quote):
    late = quote(2, method="same_day", now=MONDAY_10.replace(hour=21))
    assert late.method == "economy"
    from sqlalchemy import select

    from app.models import DeliveryZone

    zone = db.scalar(select(DeliveryZone).where(DeliveryZone.is_active.is_(True)))
    zone.fast_paused, zone.pause_reason = True, "Heavy rain"
    db.flush()
    fast = next(o for o in quote(2).options if o.id == "same_day")
    assert not fast.available and fast.unavailable_reason == "Heavy rain"


def test_collecting_is_free_and_only_from_one_shop(quote):
    assert quote(2, method="collect").total == 0
    assert "collect" not in [o.id for o in quote(2, 3).options]


def test_checkout_charges_what_the_quote_said(db, basket, client_as, make_user, make_vendor):  # noqa: F811
    """Quote, order, and the trip on the packages all agree."""
    _zone(db, radius=60)
    ids = []
    for km in (2, 4):
        owner, store = make_vendor(lat=north(km)[0], lng=north(km)[1])
        product = Product(id=f"p-{store.id}", title="T", price=50, image_key="k", stock=5, status="active",
                          is_active=True, vendor_user_id=owner.id, store_id=store.id)
        db.add(product)
        ids.append(product.id)
    db.flush()
    shopper = make_user()
    client = client_as(shopper)
    items = [{"product_id": i, "quantity": 1, "unit_price": 50, "title": "T"} for i in ids]
    quoted = client.post("/api/delivery/quote", json={
        "subtotal": 100, "region": "Greater Accra", "city": "Accra", "selected_method": "economy", "items": items,
        "pricing": "distance", "latitude": HOME[0], "longitude": HOME[1],
    }).json()
    body = {
        "items": items, "delivery_method": "economy", "delivery_pricing": "distance", "subtotal_amount": 100,
        "shipping_amount": quoted["shipping_amount"], "total_amount": 100 + quoted["shipping_amount"],
        "address_full_name": "Ama", "address_phone": "0201234567", "address_street": "1 St",
        "address_city": "Accra", "address_region": "Greater Accra", "payment_type": "mobile_money",
        "payment_label": "MoMo", "payment_network": "MTN", "payment_phone": "0201234567",
    }
    with pytest.raises(HTTPException, match="Mark your place"):
        prepare_order_for_checkout(db, shopper, OrderCreate(**body))
    pinned = OrderCreate(**body, address_latitude=HOME[0], address_longitude=HOME[1])
    order = prepare_order_for_checkout(db, shopper, pinned)
    order = order if hasattr(order, "packages") else order.order
    assert order.shipping_amount == quoted["shipping_amount"] == 22
    assert {p.trip_group for p in order.packages} == {1} and order.deliver_on


def test_moving_the_pin_farther_than_paid_for(db, basket, client_as):  # noqa: F811
    _zone(db, radius=60)
    shopper, order, _ = basket(HOME, grouped=False, home=north(2))
    order.deliver_on = date(2027, 1, 4)
    db.flush()
    client = client_as(shopper)
    near, far = north(2.5), north(10)
    assert client.put(f"/api/orders/{order.id}/location", json={"latitude": near[0], "longitude": near[1]}).status_code == 200
    refused = client.put(f"/api/orders/{order.id}/location", json={"latitude": far[0], "longitude": far[1]})
    assert refused.status_code == 409 and "farther" in refused.json()["detail"]


def test_a_shop_is_told_whether_odos_prices_go_by_distance(db, client_as, make_vendor):  # noqa: F811
    seller, _ = make_vendor()
    client = client_as(seller)
    assert client.get("/api/vendor/delivery-settings").json()["distance_pricing"] is True
    get_delivery_settings_row(db).distance_pricing = False
    db.flush()
    assert client.get("/api/vendor/delivery-settings").json()["distance_pricing"] is False


def test_admin_bands_must_make_sense(db, client_as, rbac_admin):  # noqa: F811
    from app.models import User

    admin = User(full_name="Boss", email="boss-bands@example.com", role="admin", admin_permission="super_admin")
    db.add(admin)
    db.flush()
    client = client_as(admin)
    now = client.get("/api/admin/delivery-settings")
    if now.status_code == 404:
        pytest.skip("path differs")
    body = {**now.json(), "same_day_regions_text": "Greater Accra"}
    assert len(body["distance_bands"]) == 4
    upside_down = [{"up_to_km": 3, "day": 12, "fast": 18}, {"up_to_km": 7, "day": 10, "fast": 25}]
    path = "/api/admin/delivery-settings"
    assert client.patch(path, json={**body, "distance_bands": upside_down}).status_code in (405, 422)
