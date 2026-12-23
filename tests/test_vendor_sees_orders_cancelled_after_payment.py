"""Vendors see orders a shopper cancelled after paying, never unpaid ones.

Found on staging: a shopper paid, then cancelled, and the order vanished from
the vendor's Orders page, though the vendor had been told about it and may
have started on it. An order cancelled before payment was never a job and
stays hidden. Sales figures still leave cancelled orders out.
"""

from __future__ import annotations

import uuid

import pytest
from test_wallet_paid_cancellations_refund_to_wallet import CUSTOMER_REASON, _paid_order

from app.models import Order, OrderItem
from app.models.order import OrderPackage


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.controllers.order_controller as order_controller

    monkeypatch.setattr(order_controller, "_broadcast_order_realtime", lambda *_a, **_k: None)


def _approve(db, vendor):
    from app.models.user import VendorStatus

    vendor.vendor_status = VendorStatus.APPROVED
    db.commit()


def _unpaid_cancelled_order(db, vendor, shopper):
    from app.models import Product

    pid = f"qa-unpaid-{uuid.uuid4().hex[:8]}"
    db.add(Product(id=pid, title=pid, price=50, image_key="qa", stock=5, status="active",
                   is_active=True, vendor_user_id=vendor.id))
    db.flush()
    order = Order(order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
                  subtotal_amount=50.0, shipping_amount=0.0, discount_amount=0.0, total_amount=50.0,
                  address_full_name="T", address_phone="0200000000", address_street="1 St",
                  address_city="Accra", address_region="Greater Accra",
                  payment_type="momo", payment_provider="momo", payment_label="momo",
                  status="cancelled", payment_status="pending")
    order.items.append(OrderItem(product_id=pid, title="B", quantity=1, unit_price=50.0,
                                 line_total=50.0, vendor_user_id=vendor.id))
    db.add(order)
    db.flush()
    db.add(OrderPackage(order_id=order.id, vendor_user_id=vendor.id, package_number=1,
                        delivery_fee=0.0, vendor_status="pending"))
    db.commit()
    return order


def test_paid_then_cancelled_shows_and_unpaid_cancelled_does_not(db, make_user):
    from app.controllers.order_cancellation_controller import request_cancellation
    from app.controllers.vendor_controller import list_vendor_orders, list_vendor_orders_payloads

    paid, shopper, vendor = _paid_order(db, make_user, paid_with="momo")
    request_cancellation(db, shopper, str(paid.id), reason_code=CUSTOMER_REASON)
    unpaid = _unpaid_cancelled_order(db, vendor, shopper)
    _approve(db, vendor)

    shown = {str(o.id) for o in list_vendor_orders(db, vendor)}
    assert str(paid.id) in shown
    assert str(unpaid.id) not in shown

    # Sales, analytics and reminders read the to-do list, which stays without it.
    working = {str(o.id) for o in list_vendor_orders_payloads(db, vendor)}
    assert str(paid.id) not in working


def test_another_vendor_does_not_see_it(db, make_user):
    from app.controllers.order_cancellation_controller import request_cancellation
    from app.controllers.vendor_controller import list_vendor_orders

    paid, shopper, _vendor = _paid_order(db, make_user, paid_with="momo")
    request_cancellation(db, shopper, str(paid.id), reason_code=CUSTOMER_REASON)
    stranger = make_user("vendor")
    _approve(db, stranger)

    assert str(paid.id) not in {str(o.id) for o in list_vendor_orders(db, stranger)}
