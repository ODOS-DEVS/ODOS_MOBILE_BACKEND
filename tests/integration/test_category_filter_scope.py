"""A category must describe the product, not the shop it sits in.

A store declares who it serves through `audience_slugs`. That used to be OR-ed into the
category filter, so every product in a store that had ticked "men" answered a `gents`
query. On live data one beauty shop serving women, men and beauty put 58 skincare products
into Gents against the 19 that were genuinely menswear — a shopper tapping Gents mostly got
women's skincare, and the website disagreed with the phone app because it filtered on the
product's own data instead.

`audience` remains the parameter that searches store tags. These tests pin the boundary
between the two so it cannot quietly move back.
"""

from __future__ import annotations

import uuid

from tests.conftest import requires_db

pytestmark = requires_db


def _store(db, make_user, *, category: str, audience_slugs: list[str] | None = None):
    from app.models import Store

    vendor = make_user(role="vendor")
    store = Store(
        id=f"store-{uuid.uuid4().hex[:12]}",
        slug=f"store-{uuid.uuid4().hex[:12]}",
        title="Test Store",
        category=category,
        image_key="stores/test.png",
        vendor_user_id=vendor.id,
        audience_slugs=audience_slugs or [],
    )
    db.add(store)
    db.flush()
    return store


def _product(db, store, *, title: str, category: str, category_slugs: list[str]):
    from app.models import Product

    product = Product(
        id=f"prod-{uuid.uuid4().hex[:12]}",
        title=title,
        price=1000,
        image_key="products/test.png",
        store_id=store.id,
        category=category,
        category_slugs=category_slugs,
        stock=5,
        is_active=True,
        status="active",
    )
    db.add(product)
    db.flush()
    return product


def test_a_shop_serving_men_does_not_put_its_skincare_into_gents(db, make_user):
    """The exact shape of the live bug: one shop, three audiences, 58 wrong results."""
    from app.controllers.catalog_controller import list_catalog_products

    beauty_shop = _store(db, make_user, category="Beauty & Personal Care", audience_slugs=["beauty", "ladies", "gents"])
    skincare = _product(
        db, beauty_shop, title="Face serum", category="Beauty & Cosmetics", category_slugs=["beauty-cosmetics"]
    )

    menswear_shop = _store(db, make_user, category="Gents", audience_slugs=["gents"])
    shirt = _product(db, menswear_shop, title="Oxford shirt", category="Gents", category_slugs=["gents"])

    found = {p.id for p in list_catalog_products(db, category="gents")}

    assert shirt.id in found, "a product filed under Gents must appear in Gents"
    assert skincare.id not in found, "a beauty product must not appear in Gents because its shop serves men"


def test_the_products_own_audience_still_counts(db, make_user):
    """A product filed as menswear belongs in Gents even with no category_slugs.

    This is product-level and was never the bug — the removal must not take it with it.
    """
    from app.controllers.catalog_controller import list_catalog_products
    from app.models import Product

    shop = _store(db, make_user, category="General", audience_slugs=[])
    product = Product(
        id=f"prod-{uuid.uuid4().hex[:12]}",
        title="Men's belt",
        price=1000,
        image_key="products/belt.png",
        store_id=shop.id,
        audience_slug="gents",
        stock=5,
        is_active=True,
        status="active",
    )
    db.add(product)
    db.flush()

    found = {p.id for p in list_catalog_products(db, category="gents")}
    assert product.id in found


def test_audience_still_searches_store_tags(db, make_user):
    """`audience` is the parameter that means "shops for this group" — unchanged."""
    from app.controllers.catalog_controller import list_catalog_products

    shop = _store(db, make_user, category="Beauty & Personal Care", audience_slugs=["gents"])
    serum = _product(
        db, shop, title="Face serum", category="Beauty & Cosmetics", category_slugs=["beauty-cosmetics"]
    )

    found = {p.id for p in list_catalog_products(db, audience="gents")}
    assert serum.id in found, "audience intentionally reaches products through their store's tags"
