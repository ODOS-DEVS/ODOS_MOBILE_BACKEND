"""A seller names pictures by address, and dropping one deletes the file behind it.

So a seller could put another shop's photo on their own product, take it off
again, and the other shop's photo was gone from storage.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi import HTTPException

from app.controllers import vendor_controller
from app.models import Order, OrderItem, Store, User, UserRole
from app.models.catalog import Product
from app.models.user import VendorStatus
from app.schemas.vendor import VendorProductCreate, VendorProductUpdate


def _seller(db) -> User:
    seller = User(
        full_name="QA Seller",
        email=f"qa-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.VENDOR,
        vendor_status=VendorStatus.APPROVED,
    )
    db.add(seller)
    db.flush()
    slug = f"qa-{uuid.uuid4().hex[:12]}"
    db.add(Store(id=slug, slug=slug, title="QA", image_key="qa", vendor_user_id=seller.id))
    db.flush()
    return seller


def _photo(name: str | None = None) -> str:
    return f"https://res.cloudinary.com/odos/image/upload/v1/products/{name or uuid.uuid4().hex}.jpg"


def _product(db, seller: User, *photos: str) -> Product:
    product = Product(
        id=f"qa-{uuid.uuid4().hex[:12]}",
        title="Kente scarf",
        category="Fashion",
        price=100,
        image_key="qa",
        image_url=photos[0],
        image_urls=list(photos),
        stock=3,
        status="active",
        vendor_user_id=seller.id,
    )
    db.add(product)
    db.flush()
    return product


@pytest.fixture
def destroyed(monkeypatch) -> list[str]:
    gone: list[str] = []
    monkeypatch.setattr(vendor_controller, "remove_media_file", gone.append)
    return gone


def _save(db, seller: User, product: Product, **changes):
    return asyncio.run(
        vendor_controller.update_vendor_product(db, seller, product.id, VendorProductUpdate(**changes))
    )


@pytest.mark.parametrize("disguise", ["{}", "{}?x=1"])
def test_another_shops_photo_cannot_be_put_on_a_product(db, destroyed, disguise):
    theirs = _photo()
    _product(db, _seller(db), theirs)
    attacker = _seller(db)
    mine = _product(db, attacker, _photo())
    named = disguise.format(theirs)

    for changes in ({"image_urls": [named]}, {"image_url": named}):
        with pytest.raises(HTTPException) as caught:
            _save(db, attacker, mine, **changes)
        assert caught.value.status_code == 400
    assert destroyed == []


def test_a_new_product_cannot_start_with_another_shops_photo(db):
    theirs = _photo()
    _product(db, _seller(db), theirs)
    attacker = _seller(db)
    payload = VendorProductCreate(
        name="Copy", description="Copy", category="Fashion", price=5, stock=1, image_url=theirs
    )
    with pytest.raises(HTTPException) as caught:
        asyncio.run(vendor_controller.create_vendor_product(db, attacker, payload, None))
    assert caught.value.status_code == 400


def test_a_seller_still_reorders_and_removes_their_own_photos(db, destroyed):
    seller = _seller(db)
    first, second = _photo(), _photo()
    product = _product(db, seller, first, second)

    _save(db, seller, product, image_urls=[second, first])
    assert product.image_url == second
    assert destroyed == []

    _save(db, seller, product, image_urls=[second])
    assert destroyed == [first]


def test_a_photo_a_copied_product_still_shows_is_kept(db, destroyed):
    seller = _seller(db)
    shared, other = _photo(), _photo()
    product = _product(db, seller, shared, other)
    _product(db, seller, shared)

    _save(db, seller, product, image_urls=[other])
    assert destroyed == []


def test_a_photo_a_past_order_still_shows_is_kept(db, destroyed):
    """Changing a product's cover took the picture out of the shopper's old orders."""
    seller = _seller(db)
    bought, unused, new = _photo(), _photo(), _photo()
    product = _product(db, seller, bought, unused, new)
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=seller.id, subtotal_amount=100, total_amount=100,
        address_full_name="T", address_phone="0", address_street="1", address_city="Accra",
        address_region="Greater Accra", payment_type="card", payment_label="Card",
    )
    order.items.append(OrderItem(product_id=product.id, title="Kente scarf", quantity=1, unit_price=100,
                                 line_total=100, image_url=bought, vendor_user_id=seller.id))
    db.add(order)
    db.flush()

    _save(db, seller, product, image_urls=[new])
    assert destroyed == [unused]
