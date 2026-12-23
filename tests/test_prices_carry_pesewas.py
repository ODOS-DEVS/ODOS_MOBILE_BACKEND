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
