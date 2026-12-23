"""D9 / UX-013: prices carry pesewas and are never silently rewritten."""

from __future__ import annotations

import uuid

import pytest
from pydantic import BaseModel, ValidationError


def test_price_input_accepts_two_decimals_and_rejects_the_rest():
    from app.schemas.money import parse_price

    assert parse_price("150.50") == 150.5
    assert parse_price("150") == 150
    assert parse_price(150.5) == 150.5
    assert parse_price(" 0.29 ") == 0.29
    assert parse_price("") is None
    for bad in ("150.505", "0", "-1", "abc", "NaN", "Infinity", "1e400", True, "150,50"):
        with pytest.raises(ValueError):
            parse_price(bad)


def test_price_output_keeps_whole_cedis_as_integers():
    from app.schemas.money import PriceOut

    class Out(BaseModel):
        price: PriceOut

    assert Out(price=150.0).model_dump(mode="json") == {"price": 150}
    assert Out(price=150.5).model_dump(mode="json") == {"price": 150.5}
    assert Out(price=150.5).model_dump_json() == '{"price":150.5}'


def test_vendor_product_schema_rejects_three_decimals_with_422_shape():
    from app.schemas.vendor import VendorProductCreate

    base = dict(name="Mug", description="A ceramic mug for tea", category="Home", stock=1)
    assert VendorProductCreate(price="150.50", **base).price == 150.5
    with pytest.raises(ValidationError):
        VendorProductCreate(price="150.505", **base)
    with pytest.raises(ValidationError):
        VendorProductCreate(price="0", **base)


def test_a_pesewa_price_round_trips_through_the_database(db, make_user):
    from app.models import Product

    vendor = make_user("vendor")
    product = Product(id=f"qa-pes-{uuid.uuid4().hex[:8]}", title="Mug", price=150.5, old_price=199.99,
                      image_key="qa", stock=1, status="active", is_active=True, vendor_user_id=vendor.id)
    db.add(product)
    db.flush()
    db.expire(product)
    assert product.price == 150.5
    assert product.old_price == 199.99


# --- UX-027 / D20: listed exactly as stored, and buyable at that price ---------------

def _pesewa_product(db, make_user):
    from app.models import Product, Store, VendorStatus

    vendor = make_user("vendor")
    vendor.vendor_status = VendorStatus.APPROVED
    store = Store(id=f"st-pes-{uuid.uuid4().hex[:8]}", slug=f"pes-{uuid.uuid4().hex[:8]}", title="Pesewa shop",
                  image_key="qa", vendor_user_id=vendor.id, status="active", is_active=True)
    store.offerings = ["products"]
    db.add(store)
    db.flush()
    product = Product(id=f"qa-pes-{uuid.uuid4().hex[:8]}", title="Mug", price=150.5, old_price=199.99,
                      image_key="qa", stock=5, status="active", is_active=True, vendor_user_id=vendor.id,
                      store_id=store.id)
    db.add(product)
    db.flush()
    return product


def test_the_catalogue_lists_a_pesewa_price_exactly(db, make_user):
    from app.controllers.catalog_controller import serialize_catalog_products

    product = _pesewa_product(db, make_user)
    [listed] = serialize_catalog_products(db, [product])
    assert listed.price == 150.5
    assert listed.old_price == 199.99
    assert listed.model_dump(mode="json")["price"] == 150.5


def test_checkout_accepts_the_listed_pesewa_price(db, make_user):
    """The listing price is what the cart sends; checkout must agree with it.

    The listing used to say 150 for a 150.50 product, and checkout refused
    that as "Some item prices changed", so the product could never be bought.
    """
    from fastapi import HTTPException

    from app.controllers.catalog_controller import serialize_catalog_products
    from app.controllers.order_controller import prepare_order_for_checkout
    from app.schemas.order import OrderCreate

    product = _pesewa_product(db, make_user)
    shopper = make_user()
    [listed] = serialize_catalog_products(db, [product])

    def attempt(unit_price):
        payload = OrderCreate(
            items=[{"product_id": product.id, "title": "Mug", "quantity": 2, "unit_price": unit_price}],
            subtotal_amount=round(unit_price * 2, 2), shipping_amount=0, total_amount=round(unit_price * 2, 2),
            address_full_name="T", address_phone="0200000000", address_street="1 St", address_city="Accra",
            address_region="Greater Accra", payment_type="card", payment_label="Card",
        )
        try:
            prepare_order_for_checkout(db, shopper, payload)
            return "ok"
        except HTTPException as exc:
            return str(exc.detail)

    assert "prices changed" not in attempt(float(listed.price))
    assert "prices changed" in attempt(150.0)  # the old whole-cedi listing
