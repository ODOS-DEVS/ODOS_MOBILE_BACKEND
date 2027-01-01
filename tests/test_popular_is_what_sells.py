"""Popular and trending come from real orders, paid for and not called off."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from test_provider_projects import _store

from app.controllers.catalog_controller import list_catalog_products
from app.models import Order, OrderItem, Product
from app.services.enhanced_recommendation_service import get_trending_products


def test_popular_and_trending_follow_what_is_bought(db, make_user):
    vendor, shopper = make_user(role="vendor"), make_user()
    store = _store(db, vendor)
    store.status = "active"
    store.audience_slugs = ["men"]

    def product(title, **over):
        row = Product(**{
            "id": f"p-{uuid.uuid4().hex[:10]}", "title": title, "category": "Clothes", "price": 50, "stock": 40,
            "status": "active", "is_active": True, "image_key": "k.jpg", "store_id": store.id,
            "vendor_user_id": vendor.id, **over,
        })
        db.add(row)
        db.flush()
        return row

    def buy(row, quantity, status="processing", payment_status="paid", days_ago=1):
        total = 50 * quantity
        order = Order(
            order_number=f"ORD-{uuid.uuid4().hex[:8]}", user_id=shopper.id, status=status,
            payment_status=payment_status, subtotal_amount=total, shipping_amount=0, total_amount=total,
            address_full_name="A", address_phone="0244123456", address_street="S", address_city="Accra",
            address_region="Greater Accra", payment_type="card", payment_label="Card",
            paid_at=datetime.now(UTC) - timedelta(days=days_ago),
        )
        db.add(order)
        db.flush()
        db.add(OrderItem(
            order_id=order.id, product_id=row.id, vendor_user_id=vendor.id, store_id=store.id,
            title=row.title, quantity=quantity, unit_price=50, line_total=total,
        ))
        db.flush()

    picked = product("Picked", placement_tags=["popular"])
    few, many, called_off, old, hidden = (product(t) for t in ("Few", "Many", "Called off", "Old", "Hidden"))
    product("Never sold")
    buy(few, 1)
    buy(many, 6, status="delivered")
    buy(called_off, 9, status="cancelled")
    buy(old, 9, days_ago=200)
    buy(hidden, 9)
    hidden.is_active = False
    db.flush()

    for asked in ({}, {"audience": "men"}):
        found = list_catalog_products(db, placement="popular", store_id=store.id, **asked)
        assert [row.title for row in found] == ["Picked", "Many", "Few"]
    assert picked.id in {row.id for row in found}
    # Being packed counts too. Only delivered orders used to.
    trending = get_trending_products(db)["scores"]
    assert {few.id, many.id} <= set(trending)
    assert not {called_off.id, old.id, hidden.id} & set(trending)
