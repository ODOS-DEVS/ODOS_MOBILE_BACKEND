"""A product can be reviewed once its own package arrives, not when the whole order does."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from app.controllers.review_controller import upsert_review
from app.models import Order, OrderItem, OrderPackage, Product, VendorStatus
from app.schemas.review import ReviewUpsert


def _order(db, make_user, *stages: str):
    shopper = make_user()
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
        subtotal_amount=100, total_amount=100, address_full_name="T", address_phone="0", address_street="1",
        address_city="Accra", address_region="Greater Accra", payment_type="card", payment_label="Card",
        status="processing", vendor_status="processing", payment_status="paid", placed_at=datetime.now(UTC),
    )
    for stage in stages:
        seller = make_user("vendor")
        seller.vendor_status = VendorStatus.APPROVED
        product = Product(id=f"rev-{uuid.uuid4().hex[:10]}", title="Vase", price=50, image_key="qa", stock=5,
                          status="active", is_active=True, vendor_user_id=seller.id)
        db.add(product)
        order.items.append(OrderItem(product_id=product.id, title="Vase", quantity=1, unit_price=50,
                                     line_total=50, vendor_user_id=seller.id))
        order.packages.append(OrderPackage(vendor_user_id=seller.id, vendor_status=stage))
    db.add(order)
    db.flush()
    return shopper, order


def _review(order: Order, at: int) -> ReviewUpsert:
    return ReviewUpsert(order_id=order.id, product_id=order.items[at].product_id, rating=5, comment="Lovely and well made")


def test_what_has_arrived_can_be_reviewed_while_the_rest_is_packed(db, make_user):
    shopper, order = _order(db, make_user, "delivered", "processing")
    assert upsert_review(db, shopper, _review(order, 0)).rating == 5


def test_what_has_not_arrived_cannot(db, make_user):
    shopper, order = _order(db, make_user, "delivered", "processing")
    with pytest.raises(HTTPException, match="Only delivered"):
        upsert_review(db, shopper, _review(order, 1))
