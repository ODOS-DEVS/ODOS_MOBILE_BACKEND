"""A shop's best sellers count its own packages, not what became of the whole order."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from app.controllers.vendor_controller import fetch_vendor_analytics, list_vendor_product_performance
from app.models import Order, OrderItem, OrderPackage, Product, VendorStatus


def _shop(db, make_user):
    seller = make_user("vendor")
    seller.vendor_status = VendorStatus.APPROVED
    product = Product(id=f"own-{uuid.uuid4().hex[:10]}", title="Vase", price=50, image_key="qa", stock=5,
                      status="active", is_active=True, vendor_user_id=seller.id)
    db.add(product)
    return seller, product


def test_a_package_this_shop_cancelled_is_not_a_sale(db, make_user):
    ours, vase = _shop(db, make_user)
    theirs, lamp = _shop(db, make_user)
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=make_user().id,
        subtotal_amount=100, total_amount=100, address_full_name="T", address_phone="0", address_street="1",
        address_city="Accra", address_region="Greater Accra", payment_type="card", payment_label="Card",
        # The other shop delivered, so the order as a whole did too.
        status="delivered", vendor_status="delivered", payment_status="paid", placed_at=datetime.now(UTC),
    )
    for seller, product, stage in ((ours, vase, "cancelled"), (theirs, lamp, "delivered")):
        order.items.append(OrderItem(product_id=product.id, title=product.title, quantity=1, unit_price=50,
                                     line_total=50, vendor_user_id=seller.id))
        order.packages.append(OrderPackage(vendor_user_id=seller.id, vendor_status=stage))
    db.add(order)
    db.flush()

    assert list_vendor_product_performance(db, ours) == []
    assert fetch_vendor_analytics(db, ours).top_products == []
    assert [row.units_sold for row in list_vendor_product_performance(db, theirs)] == [1]
    assert [row.units_sold for row in fetch_vendor_analytics(db, theirs).top_products] == [1]
