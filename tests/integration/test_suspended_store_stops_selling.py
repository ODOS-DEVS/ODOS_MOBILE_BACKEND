"""Suspending a shop takes its products off the site.

Suspension used to change stores.status and nothing else. The shopper-facing
filter checked the product — active, in stock — and never the shop, so a
suspended vendor's goods stayed listed, searchable and buyable. The vendor went
on taking orders and money while ODOS believed it had stopped them.

Every shopper surface runs through this one filter — catalogue, deals,
campaigns, recommendations — so these pin it at the filter rather than at six
call sites that could each drift.
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from tests.conftest import requires_db

pytestmark = requires_db


def _store(db, make_user, *, status: str = "active"):
    from app.models import Store

    store = Store(
        id=f"store-{uuid.uuid4().hex[:12]}",
        slug=f"store-{uuid.uuid4().hex[:12]}",
        title="Test Store",
        category="Beauty & Personal Care",
        image_key="stores/test.png",
        vendor_user_id=make_user(role="vendor").id,
        status=status,
    )
    db.add(store)
    db.flush()
    return store


def _product(db, store):
    from app.models import Product

    product = Product(
        id=f"prod-{uuid.uuid4().hex[:12]}",
        title="Face serum",
        price=15000,
        image_key="products/serum.png",
        store_id=store.id if store else None,
        vendor_user_id=store.vendor_user_id if store else None,
        stock=5,
        is_active=True,
        status="active",
    )
    db.add(product)
    db.flush()
    return product


def _visible_ids(db):
    from app.models import Product
    from app.services.inventory_service import customer_visible_product_filters

    return {p.id for p in db.scalars(select(Product).where(customer_visible_product_filters())).all()}


def test_an_open_shops_product_is_on_sale(db, make_user):
    product = _product(db, _store(db, make_user, status="active"))
    assert product.id in _visible_ids(db)


def test_suspending_a_shop_takes_its_products_down(db, make_user):
    """The whole point. The product itself is untouched — active and in stock."""
    store = _store(db, make_user, status="active")
    product = _product(db, store)
    assert product.id in _visible_ids(db)

    store.status = "suspended"
    db.flush()

    assert product.id not in _visible_ids(db)
    # Nothing about the product changed; it is the shop that closed.
    assert product.is_active is True
    assert product.status == "active"
    assert product.stock == 5


def test_lifting_a_suspension_puts_them_back(db, make_user):
    store = _store(db, make_user, status="suspended")
    product = _product(db, store)
    assert product.id not in _visible_ids(db)

    store.status = "active"
    db.flush()

    assert product.id in _visible_ids(db)


def test_a_product_with_no_shop_is_not_sold(db, make_user):
    """Nobody is answerable for fulfilling it. 36 such rows exist on staging."""
    orphan = _product(db, None)
    assert orphan.id not in _visible_ids(db)


def test_one_suspension_does_not_touch_another_shop(db, make_user):
    open_store, shut_store = _store(db, make_user), _store(db, make_user, status="suspended")
    still_selling, taken_down = _product(db, open_store), _product(db, shut_store)

    visible = _visible_ids(db)
    assert still_selling.id in visible
    assert taken_down.id not in visible
