"""BIZ-025: same-day is offered only where it is actually served.

The city check used substrings both ways, so "Wa" (inside "Dodowa") and
"Lawra"/"Salaga" (containing the alias "la") were quoted and sold same-day
delivery 600 km from Accra. Regions were free text, so "Lagos" was accepted.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.core.ghana_regions import GHANA_REGIONS, canonical_region
from app.services.delivery_service import (
    ACCRA_TZ,
    DEFAULT_DELIVERY_CONFIG as CONFIG,
    DeliveryConfig,
    build_delivery_options,
    is_same_day_eligible_location,
)

OPEN = datetime(2026, 12, 23, 9, 0, tzinfo=ACCRA_TZ)  # a Wednesday morning


@pytest.mark.parametrize("region,city", [
    ("Upper West", "Wa"),
    ("Upper West", "Lawra"),
    ("Savannah", "Salaga"),
    ("Northern", "Tamale"),
    ("Upper East", "Bolgatanga"),
    ("Ashanti", "Accra"),       # an Accra-sounding town does not override the region
    ("", "Wa"),
    ("", "Lawra"),
])
def test_far_addresses_are_not_same_day(region, city):
    assert not is_same_day_eligible_location(region=region, city=city, config=CONFIG)
    same_day = next(o for o in build_delivery_options(
        subtotal=100, region=region, city=city, config=CONFIG, now=OPEN) if o.id == "same_day")
    assert not same_day.available
    assert same_day.eta == "Greater Accra only"


@pytest.mark.parametrize("region,city", [
    ("Greater Accra", "Accra"),
    ("greater  accra region", "anywhere"),
    ("", "East Legon"),
    ("", "  la "),
    ("", "Dodowa"),
    ("", "Teshie Nungua"),     # listed as teshie-nungua
    ("Central", "Kasoa"),      # the one listed border town, in its own region
])
def test_the_accra_area_still_is(region, city):
    assert is_same_day_eligible_location(region=region, city=city, config=CONFIG)


def test_a_border_town_needs_its_own_region():
    assert not is_same_day_eligible_location(region="Volta", city="Kasoa", config=CONFIG)


def test_the_operators_list_is_matched_whole():
    config = DeliveryConfig(same_day_regions=("ashanti", "kumasi"))
    assert is_same_day_eligible_location(region="Ashanti", city="x", config=config)
    assert is_same_day_eligible_location(region="", city=" KUMASI ", config=config)
    assert not is_same_day_eligible_location(region="", city="Kumasi North", config=config)
    assert not is_same_day_eligible_location(region="Greater Accra", city="Accra", config=config)


def test_all_sixteen_regions_are_known_and_nothing_else():
    assert len(GHANA_REGIONS) == 16
    assert canonical_region(" upper-west ") == "Upper West"
    assert canonical_region("Greater Accra Region") == "Greater Accra"
    for bad in ("Lagos", "Accra", "GA", "Upper", ""):
        assert canonical_region(bad) is None


def test_the_quote_refuses_an_unknown_region_with_422(db):
    from fastapi.testclient import TestClient

    from app.core.database import get_db
    from app.main import app

    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        refused = client.post("/api/delivery/quote", json={"subtotal": 100, "region": "Lagos", "city": "Ikeja"})
        assert refused.status_code == 422
        assert "16 regions" in refused.text
        far = client.post("/api/delivery/quote", json={"subtotal": 100, "region": "Upper West", "city": "Wa",
                                                       "selected_method": "same_day"})
        assert far.status_code == 200, far.text
        [same_day] = [o for o in far.json()["options"] if o["id"] == "same_day"]
        assert same_day["available"] is False
        assert far.json()["selected_method"] != "same_day"
    finally:
        app.dependency_overrides.pop(get_db, None)


def _order(**overrides):
    from app.schemas.order import OrderCreate

    fields = dict(
        items=[{"product_id": "p", "title": "Mug", "quantity": 1, "unit_price": 10}],
        subtotal_amount=10, shipping_amount=0, total_amount=10,
        address_full_name="T", address_phone="0200000000", address_street="1 St", address_city="Accra",
        address_region="Greater Accra", payment_type="card", payment_label="Card",
    )
    fields.update(overrides)
    return OrderCreate(**fields)


def test_an_order_needs_a_real_region():
    with pytest.raises(ValidationError, match="16 regions"):
        _order(address_region="Lagos")
    assert _order(address_region="greater accra").address_region == "Greater Accra"


def test_a_saved_address_needs_a_real_region():
    from app.schemas.account import AddressCreate, AddressUpdate

    base = dict(full_name="Ama", phone="0200000000", street="1 Main St", city="Accra")
    with pytest.raises(ValidationError, match="16 regions"):
        AddressCreate(**base, region="Lagos")
    with pytest.raises(ValidationError, match="16 regions"):
        AddressUpdate(region="Lagos")
    assert AddressUpdate(region="upper west").region == "Upper West"
    assert AddressUpdate().region is None


def test_checkout_says_why_same_day_was_refused(db, make_user):
    from app.controllers.order_controller import prepare_order_for_checkout
    from app.models import Product, Store, VendorStatus

    vendor = make_user("vendor")
    vendor.vendor_status = VendorStatus.APPROVED
    suffix = uuid.uuid4().hex[:8]
    store = Store(id=f"st-sd-{suffix}", slug=f"sd-{suffix}", title="Same-day shop", image_key="qa",
                  vendor_user_id=vendor.id, status="active", is_active=True)
    store.offerings = ["products"]
    db.add(store)
    db.flush()
    product = Product(id=f"qa-sd-{suffix}", title="Mug", price=100, image_key="qa", stock=5, status="active",
                      is_active=True, vendor_user_id=vendor.id, store_id=store.id)
    db.add(product)
    db.flush()

    payload = _order(items=[{"product_id": product.id, "title": "Mug", "quantity": 1, "unit_price": 100}],
                     subtotal_amount=100, shipping_amount=49, total_amount=149, delivery_method="same_day",
                     address_city="Wa", address_region="Upper West")
    with pytest.raises(HTTPException) as refused:
        prepare_order_for_checkout(db, make_user(), payload)
    assert refused.value.status_code == 400
    assert "Same-day delivery isn't available" in refused.value.detail
    assert "Delivery fee changed" not in refused.value.detail
