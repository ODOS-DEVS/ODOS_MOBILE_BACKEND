"""What someone saves to be found by reaches the shop and the rider."""

import pytest
from pydantic import ValidationError

from app.core.address_words import near_words, spoken_line
from app.models import Order
from app.schemas.account import AddressCreate, AddressUpdate
from app.schemas.order import OrderCreate
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    clean_zones,
    dispatch_on,
    make_paid_order,
    make_rider,
    make_vendor,
)
from tests.test_delivery_stage2 import _verify_pickup, _zone, sentinel_codes  # noqa: F401  (fixtures)

WHO = {"full_name": "Ama Mensah", "phone": "0241234567", "city": "Kasoa", "region": "Central"}
ORDER = {
    "items": [{"product_id": "p", "title": "Beads", "quantity": 1, "unit_price": 10}],
    "subtotal_amount": 10, "shipping_amount": 5, "total_amount": 15,
    "address_full_name": "Ama Mensah", "address_phone": "0241234567", "address_city": "Kasoa", "address_region": "Central",
    "payment_type": "momo", "payment_label": "MTN",
}


@pytest.mark.parametrize(
    ("typed", "said"),
    [("Melcom", "Near Melcom"), ("behind Melcom", "Behind Melcom"), ("Opposite the church", "Opposite the church"), ("Nearline shop", "Near Nearline shop"), ("Reception is on the ground floor", "Reception is on the ground floor")],
)
def test_a_landmark_says_where(typed, said):
    assert near_words(typed) == said


def test_no_street_is_needed_when_there_is_a_landmark():
    assert AddressCreate(**WHO, landmark="Melcom").street == "Near Melcom"
    assert AddressCreate(**WHO, street="  ", landmark="Behind Melcom").street == "Behind Melcom"
    assert AddressCreate(**WHO, street="Ring Road", landmark="Melcom").street == "Ring Road"
    assert AddressUpdate(street="", landmark="Shell").street == "Near Shell"
    assert OrderCreate(**ORDER, address_landmark="Melcom").address_street == "Near Melcom"
    for make in (lambda: AddressCreate(**WHO), lambda: OrderCreate(**ORDER), lambda: AddressUpdate(street="")):
        with pytest.raises(ValidationError):
            make()


def test_a_change_that_says_nothing_of_the_street_leaves_it_alone():
    assert AddressUpdate(label="Work").model_dump(exclude_unset=True) == {"label": "Work"}


@pytest.mark.parametrize("field", ["landmark", "area", "house_number"])
def test_no_part_of_it_carries_a_link(field):
    with pytest.raises(ValidationError):
        AddressCreate(**WHO, street="Ring Road", **{field: "www.evil.com"})
    with pytest.raises(ValidationError):
        OrderCreate(**ORDER, address_street="Ring Road", **{f"address_{field}": "www.evil.com"})


def test_a_ghanapost_code_is_tidied_the_same_everywhere():
    assert AddressUpdate(gps_code=" ga-143-2301 ").gps_code == "GA-143-2301"
    assert OrderCreate(**ORDER, address_street="Ring Road", address_gps_code="ga 143 2301").address_gps_code == "GA1432301"
    with pytest.raises(ValidationError):
        AddressCreate(**WHO, street="Ring Road", gps_code="<b>x</b>")


@pytest.mark.parametrize(
    ("parts", "line"),
    [
        ({"street": "Near Melcom", "landmark": "Melcom"}, "Near Melcom"),
        (
            {"street": "Ring Road", "house_number": "12B", "landmark": "opposite Shell", "area": "Dansoman", "gps_code": "GA-143-2301"},
            "Opposite Shell, 12B Ring Road, Dansoman, GhanaPost GA-143-2301",
        ),
        ({"street": "12B Ring Road", "house_number": "12B"}, "12B Ring Road"),
        ({"street": "Near Melcom", "house_number": "4", "landmark": "Melcom"}, "Near Melcom, House 4"),
        ({"street": "Ring Road"}, "Ring Road"),
    ],
)
def test_everything_is_said_once(parts, line):
    blank = dict.fromkeys(("street", "house_number", "landmark", "area", "gps_code"))
    assert spoken_line(**{**blank, **parts}) == line


def test_an_order_reads_as_one_line():
    order = Order(address_street="Near Melcom", address_landmark="Melcom", address_area="Iron City")
    assert order.address_line == "Near Melcom, Iron City"


@requires_db
def test_the_rider_gets_all_of_it_once_they_carry_the_order(db, make_vendor, make_paid_order, make_rider):
    from types import SimpleNamespace

    from app.controllers.courier_controller import claim_delivery_offer, fetch_active_delivery
    from app.services.order_package_service import ensure_packages
    from tests.test_delivery_stage1 import _ready

    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    rider_user, courier = make_rider()
    order = make_paid_order(vendor_user, store)
    order.address_street = "x" * 200
    order.address_landmark = "opposite Melcom"
    order.address_area = "Iron City"
    order.address_gps_code = "CG-143-2301"
    ensure_packages(db, order)[0].delivery_fee = 15.0
    db.flush()
    offer, delivery = _ready(db, order, vendor_user)
    claim_delivery_offer(db, rider_user, offer.id)
    db.refresh(delivery)
    assert "Melcom" not in str(fetch_active_delivery(db, rider_user).model_dump())

    _verify_pickup(db, SimpleNamespace(rider_user=rider_user, delivery=delivery))
    seen = fetch_active_delivery(db, rider_user).model_dump()
    line = f"Opposite Melcom, {'x' * 200}, Iron City, GhanaPost CG-143-2301, Accra, Greater Accra"
    assert seen["dropoff"]["address"] == seen["dropoff_address"] == line
