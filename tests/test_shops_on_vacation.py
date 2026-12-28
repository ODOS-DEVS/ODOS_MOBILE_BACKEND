"""A shop on vacation can be opened, but takes no orders or bookings.

It used to be the wrong way round: its page answered "not found" while its
products stayed listed, and an order for them went through and was paid.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_provider_projects import _service, _store

from app.controllers.catalog_controller import get_store
from app.controllers.order_controller import _validate_checkout_items
from app.controllers.service_controller import create_customer_booking
from app.models import Product
from app.schemas.order import OrderItemCreate


@pytest.fixture
def shop(db, make_user):
    store = _store(db, make_user(role="vendor"), title="Adwoa Footwear")
    store.status = "active"
    store.is_on_vacation = True
    store.vacation_message = "Back on the 14th."
    db.flush()
    return store


def _basket(db, store):
    product = Product(
        id=f"p-{uuid.uuid4().hex[:10]}",
        title="Leather sandals",
        category="Shoes",
        price=60,
        stock=5,
        status="active",
        is_active=True,
        image_key="k.jpg",
        store_id=store.id,
        vendor_user_id=store.vendor_user_id,
    )
    db.add(product)
    db.flush()
    return [OrderItemCreate(product_id=product.id, title=product.title, quantity=1, unit_price=60)]


def test_its_page_opens_with_its_message(db, shop):
    found = get_store(db, shop.slug)
    assert found is not None
    assert found.is_on_vacation
    assert found.vacation_message == "Back on the 14th."


def test_an_order_is_refused_and_says_why(db, shop):
    basket = _basket(db, shop)
    with pytest.raises(HTTPException) as refused:
        _validate_checkout_items(db, basket)
    assert refused.value.status_code == 400
    assert "Leather sandals is on vacation" in refused.value.detail


def test_orders_work_again_when_it_is_back(db, shop):
    basket = _basket(db, shop)
    shop.is_on_vacation = False
    db.flush()
    _validate_checkout_items(db, basket)


def test_a_booking_is_refused(db, shop, make_user):
    service = _service(db, shop, "Shoe repair")
    with pytest.raises(HTTPException) as refused:
        create_customer_booking(
            db, service.id, SimpleNamespace(idempotency_key=uuid.uuid4().hex), make_user()
        )
    assert "on vacation" in refused.value.detail
