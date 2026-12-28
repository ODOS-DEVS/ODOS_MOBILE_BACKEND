"""A link to one flash sale lists that sale, and a shop's shelves show its prices."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from test_provider_projects import _store

from app.controllers.catalog_controller import list_catalog_products
from app.models import Product, StoreSection, StoreSectionProduct
from app.models.catalog import FlashSaleEvent, FlashSaleEventProduct
from app.routes.catalog import get_store_section_detail, get_store_sections


@pytest.fixture
def sale(db, make_user):
    vendor = make_user(role="vendor")
    store = _store(db, vendor)
    store.status = "active"

    def product(title, **over):
        row = Product(**{
            "id": f"p-{uuid.uuid4().hex[:10]}", "title": title, "category": "Shoes", "price": 200,
            "stock": 5, "status": "active", "is_active": True, "image_key": "k.jpg",
            "store_id": store.id, "vendor_user_id": vendor.id, **over,
        })
        db.add(row)
        return row

    now = datetime.now(UTC)
    in_sale = product("In the sale", price=200)
    other = product("Not in it")
    event = FlashSaleEvent(
        slug=f"sale-{uuid.uuid4().hex[:8]}", title="Weekend", is_active=True,
        starts_at=now - timedelta(hours=1), ends_at=now + timedelta(hours=5),
    )
    db.add(event)
    db.flush()
    db.add(FlashSaleEventProduct(
        event_id=event.id, product_id=in_sale.id, flash_sale_price=120, flash_sale_old_price=200,
    ))
    shelf = StoreSection(store_id=store.id, title="Shoes", slug="shoes", sort_order=1)
    db.add(shelf)
    db.flush()
    db.add(StoreSectionProduct(section_id=shelf.id, product_id=in_sale.id))
    db.flush()
    return event, store, in_sale, other


@pytest.mark.parametrize("placement", [None, "flash-sale"])
def test_naming_the_sale_is_enough(db, sale, placement):
    event, store, in_sale, _ = sale
    found = list_catalog_products(db, flash_event=event.slug, placement=placement)
    assert [p.id for p in found] == [in_sale.id]
    assert list_catalog_products(db, flash_event="no-such-sale", placement=placement) == []


def test_shelves_carry_the_sale(db, sale):
    event, store, _, _ = sale
    (shelf,) = get_store_sections(store.id, db)
    detail = get_store_section_detail(store.id, "shoes", db)
    for row in (shelf.products[0], detail.products[0]):
        assert row.price == 120
        assert row.flash_sale_event_slug == event.slug
