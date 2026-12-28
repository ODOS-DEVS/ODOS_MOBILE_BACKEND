"""D26 (BIZ-045): every refund books its treasury reversal.

An order refund paid to the wallet moved the money but left the treasury
showing it as held: liability, delivery reserve and commission overstated,
refunded_total short. 48 local refunds (GH₵5,988) were missing.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.models import Order, OrderItem, OrderRefund, PaymentTransaction
from app.models.order import OrderPackage
from app.models.payment import PlatformLedgerEntry

VENDOR_REASON = sorted(__import__("app.controllers.order_cancellation_controller",
                                  fromlist=["VENDOR_REASONS"]).VENDOR_REASONS)[0]


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.controllers.order_controller as order_controller

    monkeypatch.setattr(order_controller, "_broadcast_order_realtime", lambda *_a, **_k: None)


def _collected_order(db, make_user):
    from app.controllers.finance_controller import record_payment_collection
    from app.models import Product

    v1, v2, shopper = make_user("vendor"), make_user("vendor"), make_user()
    pids = []
    for vendor in (v1, v2):
        pid = f"qa-d26-{uuid.uuid4().hex[:8]}"
        db.add(Product(id=pid, title=pid, price=10, image_key="qa", stock=10, status="active",
                       is_active=True, vendor_user_id=vendor.id))
        pids.append(pid)
    db.flush()
    order = Order(order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
                  subtotal_amount=130.0, shipping_amount=19.0, discount_amount=0.0, total_amount=149.0,
                  address_full_name="T", address_phone="0200000000", address_street="1 St",
                  address_city="Accra", address_region="Greater Accra", payment_type="card",
                  payment_label="Card", status="processing", payment_status="paid")
    order.items.extend([
        OrderItem(product_id=pids[0], title="A", quantity=1, unit_price=70.0, line_total=70.0, vendor_user_id=v1.id),
        OrderItem(product_id=pids[1], title="B", quantity=1, unit_price=60.0, line_total=60.0, vendor_user_id=v2.id),
    ])
    db.add(order)
    db.flush()
    for number, (vendor, fee) in enumerate(((v1, 9.0), (v2, 10.0)), start=1):
        db.add(OrderPackage(order_id=order.id, vendor_user_id=vendor.id, package_number=number,
                            delivery_fee=fee, vendor_status="processing"))
    txn = PaymentTransaction(order_id=order.id, user_id=shopper.id, provider="simulated",
                             reference=f"REF-{uuid.uuid4().hex[:10]}", amount_subunit=14900, status="paid")
    db.add(txn)
    db.flush()
    db.refresh(order)
    account = record_payment_collection(db, order, txn, processor_fee_amount=0)
    db.flush()
    return order, account, (v1, v2)


def _snapshot(account):
    return (round(account.current_balance, 2), round(account.vendor_liability_balance, 2),
            round(account.commission_balance, 2), round(account.refunded_total, 2))


def test_wallet_refunds_release_everything_the_order_reserved(db, make_user):
    from app.controllers.order_cancellation_controller import cancel_vendor_package, settle_refund_to_wallet

    order, account, (v1, v2) = _collected_order(db, make_user)
    before_payment = None
    after_payment = _snapshot(account)
    refunds = []
    for vendor in (v1, v2):
        refund = cancel_vendor_package(db, vendor, str(order.id), vendor.id, reason_code=VENDOR_REASON)
        refunds.append(settle_refund_to_wallet(db, vendor, refund.id, actor_role="vendor"))
    db.refresh(account)
    current, liability, commission, refunded = _snapshot(account)
    paid_back = sum(r.amount for r in refunds)
    assert paid_back == 149.0
    assert current == round(after_payment[0] - paid_back, 2)
    assert refunded == round(after_payment[3] + paid_back, 2)
    # Nothing is left reserved for an order whose every package was refunded.
    reserved = after_payment[1] - liability
    assert round(reserved, 2) == round(sum(e.amount for e in db.scalars(select(PlatformLedgerEntry).where(
        PlatformLedgerEntry.order_id == order.id,
        PlatformLedgerEntry.kind.in_(["vendor_liability_reserved", "vendor_delivery_fee_reserved"])))), 2)
    assert commission == round(after_payment[2] - sum(e.amount for e in db.scalars(select(PlatformLedgerEntry).where(
        PlatformLedgerEntry.order_id == order.id, PlatformLedgerEntry.kind == "platform_commission_earned"))), 2)
    assert before_payment is None


def test_the_reversal_is_booked_once(db, make_user):
    from app.controllers.finance_controller import record_order_refund_adjustments
    from app.controllers.order_cancellation_controller import cancel_vendor_package, settle_refund_to_wallet

    order, account, (v1, _v2) = _collected_order(db, make_user)
    refund = cancel_vendor_package(db, v1, str(order.id), v1.id, reason_code=VENDOR_REASON)
    settle_refund_to_wallet(db, v1, refund.id, actor_role="vendor")
    db.refresh(account)
    once = _snapshot(account)
    assert record_order_refund_adjustments(db, db.get(OrderRefund, refund.id)) is None
    db.refresh(account)
    assert _snapshot(account) == once
    kinds = sorted(e.kind for e in db.scalars(select(PlatformLedgerEntry).where(
        PlatformLedgerEntry.order_refund_id == refund.id)))
    assert kinds == ["platform_commission_reversed", "refund_cash_out", "vendor_delivery_fee_reversed",
                     "vendor_liability_reversed"]


def test_a_manual_transfer_books_the_same_reversal(db, make_user):
    from app.controllers.order_cancellation_controller import cancel_vendor_package, mark_refund_paid

    order, _account, (_v1, v2) = _collected_order(db, make_user)
    refund = cancel_vendor_package(db, v2, str(order.id), v2.id, reason_code=VENDOR_REASON)
    admin = type(v2)(full_name="QA Admin", email=f"qa-adm-{uuid.uuid4().hex[:8]}@example.com", role="admin",
                     admin_permission="super_admin")
    db.add(admin)
    db.flush()
    mark_refund_paid(db, admin, refund.id, provider_reference="MOMO-123456")
    entries = {e.kind: e.amount for e in db.scalars(select(PlatformLedgerEntry).where(
        PlatformLedgerEntry.order_refund_id == refund.id))}
    assert entries["refund_cash_out"] == 70.0
    assert entries["vendor_delivery_fee_reversed"] == 10.0
    assert round(entries["vendor_liability_reversed"] + entries["platform_commission_reversed"], 2) == 60.0
