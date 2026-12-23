"""Decision D13: holds expire on time; paid orders that cannot go ahead are refunded.

BIZ-026  every checkout creates a pending transaction and the sweep skipped
         orders with one, so an abandoned checkout held its stock forever
BIZ-020  (reopen) an unpaid order of a since-suspended seller could still be
         paid: it went to processing and the locked-out vendor was alerted
BIZ-004  (legacy) an order placed before reservations, paid after its stock
         sold out, 409'd after capture and stuck pending with no refund
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import Order, OrderItem, OrderRefund, Product
from app.models.payment import PaymentTransaction
from app.services import order_reservation_service as svc


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.controllers.vendor_controller as vendor_controller
    from app.controllers import order_cancellation_controller, payment_controller
    from app.services import order_expiry_service

    monkeypatch.setattr(vendor_controller, "broadcast_catalog_product_change", lambda *_a, **_k: None)
    monkeypatch.setattr(order_expiry_service, "_notify", lambda *_a, **_k: None)
    monkeypatch.setattr(order_cancellation_controller, "_notify", lambda *_a, **_k: None)
    monkeypatch.setattr(payment_controller, "_dispatch_vendor_new_order_alerts",
                        lambda *a, **k: pytest.fail("vendor alerted about an order that cannot go ahead"))


def _product(db, *, stock, vendor):
    product = Product(id=f"qa-d13-{uuid.uuid4().hex[:10]}", title="Carved stool", price=100, image_key="qa",
                      stock=stock, status="active", is_active=True, vendor_user_id=vendor.id)
    db.add(product)
    db.flush()
    return product


def _order(db, shopper, product, qty=1, *, inventory_state=None):
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
        subtotal_amount=100.0 * qty, total_amount=100.0 * qty,
        address_full_name="Test", address_phone="0200000000", address_street="1 St",
        address_city="Accra", address_region="Greater Accra",
        payment_type="card", payment_label="Card",
        status="pending_payment", payment_status="pending", inventory_state=inventory_state,
    )
    order.items.append(OrderItem(product_id=product.id, title=product.title, quantity=qty,
                                 unit_price=100.0, line_total=100.0 * qty, vendor_user_id=product.vendor_user_id))
    db.add(order)
    db.flush()
    return order


def _attempt(db, order, shopper, status="pending"):
    txn = PaymentTransaction(order_id=order.id, user_id=shopper.id, provider="simulated",
                             reference=f"REF-{uuid.uuid4().hex[:10]}",
                             amount_subunit=int(round(order.total_amount * 100)), status=status)
    db.add(txn)
    db.flush()
    return txn


def _stock(db, product):
    db.refresh(product)
    return int(product.stock)


def test_an_abandoned_checkout_releases_its_stock_on_time(db, make_user):
    from app.services.order_expiry_service import expire_unpaid_orders

    vendor, shopper = make_user(), make_user()
    product = _product(db, stock=1, vendor=vendor)
    order = _order(db, shopper, product)
    svc.reserve_order_inventory(db, order)
    txn = _attempt(db, order, shopper)               # every checkout makes one
    order.created_at = datetime.now(UTC) - timedelta(hours=2)
    db.flush()
    assert _stock(db, product) == 0

    expire_unpaid_orders(db)

    db.refresh(order)
    db.refresh(txn)
    assert order.status == "expired"
    assert txn.status == "expired"
    assert _stock(db, product) == 1


def test_an_order_inside_its_window_is_left_alone(db, make_user):
    from app.services.order_expiry_service import expire_unpaid_orders

    vendor, shopper = make_user(), make_user()
    product = _product(db, stock=1, vendor=vendor)
    order = _order(db, shopper, product)
    svc.reserve_order_inventory(db, order)
    _attempt(db, order, shopper)
    expire_unpaid_orders(db)
    db.refresh(order)
    assert order.status == "pending_payment"


def test_money_landing_after_expiry_is_refunded_in_full(db, make_user):
    from app.controllers import payment_controller
    from app.services.order_expiry_service import expire_unpaid_orders

    vendor, shopper = make_user(), make_user()
    product = _product(db, stock=1, vendor=vendor)
    order = _order(db, shopper, product)
    svc.reserve_order_inventory(db, order)
    txn = _attempt(db, order, shopper)
    order.created_at = datetime.now(UTC) - timedelta(hours=2)
    db.flush()
    expire_unpaid_orders(db)

    payment_controller._apply_successful_payment(db, txn, {"status": "success", "amount": txn.amount_subunit})

    db.refresh(order)
    assert (order.status, order.payment_status, order.refund_status) == ("expired", "paid", "pending")
    assert db.scalars(select(OrderRefund).where(OrderRefund.order_id == order.id)).first() is not None
    assert _stock(db, product) == 1


def test_reconciliation_keeps_asking_about_expired_attempts():
    from app.services.payment_reconciliation_service import PENDING_ORDER_PAYMENT_STATUSES

    assert "expired" in PENDING_ORDER_PAYMENT_STATUSES


def test_a_still_pending_gateway_answer_leaves_an_expired_attempt_expired(db, make_user):
    from app.controllers.payment_controller import _mark_payment_as_unsuccessful

    vendor, shopper = make_user(), make_user()
    order = _order(db, shopper, _product(db, stock=1, vendor=vendor))
    order.status, order.payment_status = "expired", "expired"
    txn = _attempt(db, order, shopper, status="expired")
    _mark_payment_as_unsuccessful(order, txn, provider_status="pending", gateway_response=None,
                                  now=datetime.now(UTC))
    assert txn.status == "expired"
    assert order.payment_status == "expired"


def test_paying_a_suspended_sellers_order_refunds_instead_of_activating(db, make_user):
    from app.controllers import payment_controller
    from app.models.user import VendorStatus

    vendor, shopper = make_user(), make_user()
    product = _product(db, stock=2, vendor=vendor)
    order = _order(db, shopper, product)
    svc.reserve_order_inventory(db, order)
    txn = _attempt(db, order, shopper)
    vendor.vendor_status = VendorStatus.SUSPENDED
    db.flush()

    payment_controller._apply_successful_payment(db, txn, {"status": "success", "amount": txn.amount_subunit})

    db.refresh(order)
    assert order.status == "cancelled"
    assert order.payment_status == "paid"
    assert order.refund_status == "pending"
    assert order.cancellation_reason_code == "vendor_issue"
    assert _stock(db, product) == 2                    # reservation given back


def test_a_legacy_order_paid_after_its_stock_sold_out_is_refunded(db, make_user):
    from app.controllers import payment_controller

    vendor, shopper = make_user(), make_user()
    product = _product(db, stock=0, vendor=vendor)
    order = _order(db, shopper, product, inventory_state=None)   # placed before reservations
    txn = _attempt(db, order, shopper)

    payment_controller._apply_successful_payment(db, txn, {"status": "success", "amount": txn.amount_subunit})

    db.refresh(order)
    assert order.status == "cancelled"
    assert order.payment_status == "paid"
    assert order.refund_status == "pending"
    assert order.cancellation_reason_code == "out_of_stock"
    assert db.scalars(select(OrderRefund).where(OrderRefund.order_id == order.id)).first() is not None
    assert _stock(db, product) == 0


def test_a_legacy_order_with_stock_still_activates(db, make_user, monkeypatch):
    from app.controllers import order_controller, payment_controller

    monkeypatch.setattr(payment_controller, "_dispatch_vendor_new_order_alerts", lambda *a, **k: None)
    monkeypatch.setattr(payment_controller, "_dispatch_order_push", lambda *a, **k: None)
    monkeypatch.setattr(payment_controller, "_broadcast_order_realtime", lambda *a, **k: None)
    monkeypatch.setattr(order_controller, "_maybe_send_order_payment_confirmation_sms", lambda *a, **k: None)
    monkeypatch.setattr("app.controllers.behavior_controller.record_purchase_events_for_order",
                        lambda *a, **k: None)
    vendor, shopper = make_user(), make_user()
    product = _product(db, stock=3, vendor=vendor)
    order = _order(db, shopper, product, inventory_state=None)
    txn = _attempt(db, order, shopper)

    payment_controller._apply_successful_payment(db, txn, {"status": "success", "amount": txn.amount_subunit})

    db.refresh(order)
    assert order.status == "processing"
    assert order.inventory_state == "reserved"
    assert _stock(db, product) == 2                    # taken exactly once


def test_suspension_closes_the_vendors_unpaid_orders(db, make_user, monkeypatch):
    from app.services import vendor_suspension_service as vss

    monkeypatch.setattr("app.controllers.notification_controller.create_notification_event",
                        lambda *a, **k: None)
    vendor, shopper = make_user(), make_user()
    product = _product(db, stock=1, vendor=vendor)
    order = _order(db, shopper, product)
    svc.reserve_order_inventory(db, order)
    txn = _attempt(db, order, shopper)

    closed = vss.close_unpaid_orders_for_vendor(db, vendor)

    db.refresh(order)
    db.refresh(txn)
    assert closed == [order.order_number]
    assert order.status == "cancelled"
    assert txn.status == "expired"
    assert _stock(db, product) == 1
