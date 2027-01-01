"""Decision D12: a cancelled package refunds what the shopper paid for it (BIZ-022).

Before dispatch, that is its goods (net of their discount) plus its delivery
fee. After dispatch the delivery fee is kept. quote_refund read
`package.shipping_amount`, a column packages never had, so the fee was never
refunded on a vendor cancel, an admin cancel or the suspended-vendor bulk
cancel. ORD-798693 refunded 70 of 79 paid.
"""

from __future__ import annotations

import uuid

import pytest

from app.models import Order, OrderItem, OrderRefund
from app.models.order import OrderPackage

VENDOR_REASON = sorted(__import__("app.controllers.order_cancellation_controller",
                                  fromlist=["VENDOR_REASONS"]).VENDOR_REASONS)[0]


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.controllers.order_controller as order_controller

    monkeypatch.setattr(order_controller, "_broadcast_order_realtime", lambda *_a, **_k: None)


def _paid_two_vendor_order(db, make_user, *, allocated: bool):
    from app.models import Product

    v1, v2, shopper = make_user(), make_user(), make_user()
    pids = []
    for vendor in (v1, v2):
        pid = f"qa-d12-{uuid.uuid4().hex[:8]}"
        db.add(Product(id=pid, title=pid, price=10, image_key="qa", stock=10, status="active",
                       is_active=True, vendor_user_id=vendor.id))
        pids.append(pid)
    db.flush()
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
        subtotal_amount=130.0, shipping_amount=19.0, discount_amount=13.0, total_amount=136.0,
        address_full_name="T", address_phone="0200000000", address_street="1 St",
        address_city="Accra", address_region="Greater Accra", payment_type="card", payment_label="Card",
        status="processing", payment_status="paid",
    )
    a = OrderItem(product_id=pids[0], title="A", quantity=1, unit_price=70.0, line_total=70.0, vendor_user_id=v1.id)
    b = OrderItem(product_id=pids[1], title="B", quantity=1, unit_price=60.0, line_total=60.0, vendor_user_id=v2.id)
    if allocated:
        # A store voucher of v1's: all 13.00 sits on v1's line.
        a.discount_allocated, a.vendor_discount_allocated = 13.0, 13.0
        b.discount_allocated, b.vendor_discount_allocated = 0.0, 0.0
    order.items.extend([a, b])
    db.add(order)
    db.flush()
    packages = []
    for number, (vendor, fee) in enumerate(((v1, 9.0), (v2, 10.0)), start=1):
        package = OrderPackage(order_id=order.id, vendor_user_id=vendor.id, package_number=number,
                               delivery_fee=fee, vendor_status="processing")
        db.add(package)
        packages.append(package)
    db.flush()
    db.refresh(order)
    return order, packages, shopper


def test_quote_includes_the_package_delivery_fee(db, make_user):
    from app.services.refund_service import quote_refund

    order, (p1, p2), _ = _paid_two_vendor_order(db, make_user, allocated=True)
    quote = quote_refund(db, order, vendor_user_id=p2.vendor_user_id)
    assert quote.delivery_amount == 10.0
    # The store voucher was v1's: none of it is withheld from v2's goods.
    assert quote.items_amount == 60.0
    assert quote.amount == 70.0

    q1 = quote_refund(db, order, vendor_user_id=p1.vendor_user_id)
    assert (q1.items_amount, q1.delivery_amount, q1.amount) == (57.0, 9.0, 66.0)
    # Both together are exactly what was paid.
    assert q1.amount + quote.amount == order.total_amount


def test_vendor_cancel_before_dispatch_refunds_goods_and_delivery(db, make_user):
    from app.controllers.order_cancellation_controller import cancel_vendor_package

    order, (p1, p2), shopper = _paid_two_vendor_order(db, make_user, allocated=False)
    vendor = db.get(type(shopper), p2.vendor_user_id)
    refund = cancel_vendor_package(db, vendor, str(order.id), p2.vendor_user_id, reason_code=VENDOR_REASON)
    assert isinstance(refund, OrderRefund)
    assert float(refund.delivery_amount) == 10.0
    assert float(refund.amount) == pytest.approx(60.0 - 6.0 + 10.0)  # 13 x 60/130 = 6.00 withheld


def test_after_dispatch_the_delivery_fee_is_kept(db, make_user):
    from app.controllers.order_cancellation_controller import settle_cancelled_package

    order, (p1, p2), shopper = _paid_two_vendor_order(db, make_user, allocated=False)
    p2.vendor_status = "cancelled"
    refund = settle_cancelled_package(db, order, p2, initiated_by=shopper, previous_stage="out_for_delivery")
    assert float(refund.delivery_amount) == 0.0
    assert float(refund.amount) == pytest.approx(54.0)


def test_cancelling_the_last_package_stops_saying_it_is_packed(db, make_user):
    from app.controllers.order_cancellation_controller import cancel_vendor_package

    order, (p1, p2), shopper = _paid_two_vendor_order(db, make_user, allocated=False)
    order.tracking_eta = "Packed and ready to go"
    for package in (p1, p2):
        vendor = db.get(type(shopper), package.vendor_user_id)
        cancel_vendor_package(db, vendor, str(order.id), package.vendor_user_id, reason_code=VENDOR_REASON)
    assert order.status == "cancelled"
    assert order.tracking_eta is None
