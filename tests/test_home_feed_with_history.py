"""Home opens for a shopper who has looked at things.

It answered 500 for them: the ranking read each result row as if it were the
product. Only shoppers with nothing to recommend got a page.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from test_provider_projects import _store

from app.controllers.home_feed_controller import get_home_feed_full
from app.models import Product, UserBehaviorEvent


def test_home_opens_with_what_they_looked_at(db, make_user):
    vendor, shopper = make_user(role="vendor"), make_user()
    store = _store(db, vendor)
    store.status = "active"
    products = [
        Product(
            id=f"p-{uuid.uuid4().hex[:10]}", title=title, category="Clothes", price=50, stock=4,
            status="active", is_active=True, image_key="k.jpg", store_id=store.id, vendor_user_id=vendor.id,
        )
        for title in ("Seen first", "Seen last")
    ]
    db.add_all(products)
    db.flush()
    first, last = products
    now = datetime.now(UTC)
    # The first one twice, so the order can't come from the count.
    for product, minutes in ((first, 50), (first, 40), (last, 5)):
        db.add(UserBehaviorEvent(
            user_id=shopper.id, event_type="product_view", product_id=product.id,
            created_at=now - timedelta(minutes=minutes),
        ))
    db.flush()

    sections = get_home_feed_full(db, shopper)["sections"]
    assert {p.id for p in sections["recommended"]["products"]} == {first.id, last.id}
    assert [p.id for p in sections["recently_viewed"]["products"]] == [last.id, first.id]
