"""STG-1: a wallet-paid order refunds straight back into the wallet when cancelled.

Found on staging: cancelling an order paid from the ODOS wallet opened a refund
that sat in the admin queue, where the only action was "Mark paid" with a mobile
money or bank reference for a transfer that would never happen. The money came
out of the wallet without anyone approving it, so it goes back the same way.
Card and mobile-money orders still wait for an admin to send the money back.
"""

from __future__ import annotations

import uuid

import pytest

from app.models import Order, OrderItem, OrderRefund, PaymentTransaction
from app.models.order import OrderPackage

CUSTOMER_REASON = sorted(__import__("app.controllers.order_cancellation_controller",
                                    fromlist=["CUSTOMER_REASONS"]).CUSTOMER_REASONS)[0]
VENDOR_REASON = sorted(__import__("app.controllers.order_cancellation_controller",
                                  fromlist=["VENDOR_REASONS"]).VENDOR_REASONS)[0]


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.controllers.order_controller as order_controller

    monkeypatch.setattr(order_controller, "_broadcast_order_realtime", lambda *_a, **_k: None)


def _paid_order(db, make_user, *, paid_with: str):
    from app.controllers.finance_controller import record_payment_collection
    from app.models import Product

    vendor, shopper = make_user("vendor"), make_user()
    pid = f"qa-stg1-{uuid.uuid4().hex[:8]}"
    db.add(Product(id=pid, title=pid, price=200, image_key="qa", stock=5, status="active",
                   is_active=True, vendor_user_id=vendor.id))
    db.flush()
    order = Order(order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
                  subtotal_amount=200.0, shipping_amount=0.0, discount_amount=0.0, total_amount=200.0,
                  address_full_name="T", address_phone="0200000000", address_street="1 St",
                  address_city="Accra", address_region="Greater Accra",
                  payment_type=paid_with, payment_provider=paid_with, payment_label=paid_with,
                  status="pending", payment_status="paid")
    order.items.append(OrderItem(product_id=pid, title="A", quantity=1, unit_price=200.0,
                                 line_total=200.0, vendor_user_id=vendor.id))
    db.add(order)
    db.flush()
    db.add(OrderPackage(order_id=order.id, vendor_user_id=vendor.id, package_number=1,
                        delivery_fee=0.0, vendor_status="pending"))
    txn = PaymentTransaction(order_id=order.id, user_id=shopper.id, provider=paid_with,
                             reference=f"REF-{uuid.uuid4().hex[:10]}", amount_subunit=20000, status="paid")
    db.add(txn)
    db.flush()
    db.refresh(order)
    record_payment_collection(db, order, txn, processor_fee_amount=0)
    db.commit()
    return order, shopper, vendor


def _wallet_balance(db, user):
    from app.controllers.customer_wallet_controller import get_or_create_customer_wallet

    wallet = get_or_create_customer_wallet(db, user.id)
    db.refresh(wallet)
    return round(float(wallet.available_balance or 0), 2)


def test_shopper_cancelling_a_wallet_order_gets_the_money_back_in_the_wallet(db, make_user):
    from app.controllers.order_cancellation_controller import request_cancellation

    order, shopper, _ = _paid_order(db, make_user, paid_with="wallet")
    before = _wallet_balance(db, shopper)

    order = request_cancellation(db, shopper, str(order.id), reason_code=CUSTOMER_REASON)

    refund = db.query(OrderRefund).filter(OrderRefund.order_id == order.id).one()
    assert refund.status == "successful"
    assert refund.provider_reference.startswith("wallet:")
    assert _wallet_balance(db, shopper) == round(before + 200.0, 2)
    assert order.refund_status == "successful"


def test_vendor_cancelling_a_wallet_order_also_refunds_the_wallet(db, make_user):
    from app.controllers.order_cancellation_controller import cancel_vendor_package

    order, shopper, vendor = _paid_order(db, make_user, paid_with="wallet")
    before = _wallet_balance(db, shopper)

    cancel_vendor_package(db, vendor, str(order.id), vendor.id, reason_code=VENDOR_REASON)

    refund = db.query(OrderRefund).filter(OrderRefund.order_id == order.id).one()
    assert refund.status == "successful"
    assert _wallet_balance(db, shopper) == round(before + 200.0, 2)


def test_mobile_money_orders_still_wait_for_an_admin(db, make_user):
    from app.controllers.order_cancellation_controller import request_cancellation

    order, shopper, _ = _paid_order(db, make_user, paid_with="momo")
    before = _wallet_balance(db, shopper)

    request_cancellation(db, shopper, str(order.id), reason_code=CUSTOMER_REASON)

    refund = db.query(OrderRefund).filter(OrderRefund.order_id == order.id).one()
    assert refund.status == "pending"
    assert _wallet_balance(db, shopper) == before
