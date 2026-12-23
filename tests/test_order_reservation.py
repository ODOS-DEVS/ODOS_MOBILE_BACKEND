"""Checkout reserves; cancel/expiry release exactly that, once (decision D1).

BIZ-001  cancelling or expiring an unpaid order created stock
BIZ-002  cancelling an unpaid order with a payment in flight became a
         "request" the vendor was asked to answer, with "Paid order cancelled"
BIZ-003  a payment landing on a cancelled order re-activated it
BIZ-004  nothing was reserved, so the last unit / flash unit / voucher use
         could be paid for twice and the second payer was refused after capture
BIZ-009  the flash-sale per-customer limit was never enforced
"""

from __future__ import annotations

import threading
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import Order, OrderItem, OrderRefund, Product, User, UserRole
from app.services import order_reservation_service as svc


@pytest.fixture(autouse=True)
def _no_broadcast(monkeypatch):
    import app.controllers.vendor_controller as vendor_controller

    monkeypatch.setattr(vendor_controller, "broadcast_catalog_product_change", lambda *_a, **_k: None)


def _product(db, *, stock: int, vendor=None) -> Product:
    product = Product(
        id=f"qa-res-{uuid.uuid4().hex[:12]}",
        title="One-off carving",
        price=100,
        image_key="qa",
        stock=stock,
        status="active",
        is_active=True,
        vendor_user_id=vendor.id if vendor else None,
    )
    db.add(product)
    db.flush()
    return product


def _order(db, user, lines, *, persist=True, inventory_state=None, payment_status="pending",
           status="pending_payment") -> Order:
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}",
        user_id=user.id,
        subtotal_amount=100.0,
        total_amount=100.0,
        address_full_name="Test", address_phone="0200000000", address_street="1 St",
        address_city="Accra", address_region="Greater Accra",
        payment_type="card", payment_label="Card",
        status=status, payment_status=payment_status,
        inventory_state=inventory_state,
    )
    for product, qty, *flash in lines:
        order.items.append(
            OrderItem(
                product_id=product.id, title=product.title, quantity=qty,
                unit_price=100.0, line_total=100.0 * qty,
                is_flash_sale=bool(flash), flash_sale_event_id=flash[0] if flash else None,
                vendor_user_id=product.vendor_user_id,
            )
        )
    if persist:
        db.add(order)
        db.flush()
    return order


def _stock(db, product) -> int:
    db.refresh(product)
    return int(product.stock)


# --- reserve -------------------------------------------------------------------

def test_placing_an_order_takes_the_stock(db, make_user):
    product = _product(db, stock=3)
    order = _order(db, make_user(), [(product, 2)])
    svc.reserve_order_inventory(db, order)
    assert _stock(db, product) == 1
    assert order.inventory_state == "reserved"


def test_reserving_twice_takes_once(db, make_user):
    product = _product(db, stock=3)
    order = _order(db, make_user(), [(product, 1)])
    svc.reserve_order_inventory(db, order)
    svc.reserve_order_inventory(db, order)
    assert _stock(db, product) == 2


def test_two_lines_of_one_product_are_checked_together(db, make_user):
    """Each line of 2 fit in stock 3; together they do not."""
    product = _product(db, stock=3)
    order = _order(db, make_user(), [(product, 2), (product, 2)])
    with pytest.raises(HTTPException) as caught:
        svc.reserve_order_inventory(db, order)
    assert caught.value.status_code == 409
    assert "Only 3 left" in caught.value.detail
    assert _stock(db, product) == 3


def test_the_second_buyer_of_the_last_unit_is_refused_before_paying(db, make_user):
    product = _product(db, stock=1)
    first = _order(db, make_user(), [(product, 1)])
    svc.reserve_order_inventory(db, first)
    second = _order(db, make_user(), [(product, 1)])
    with pytest.raises(HTTPException) as caught:
        svc.reserve_order_inventory(db, second)
    assert caught.value.status_code == 409
    assert "out of stock" in caught.value.detail
    assert _stock(db, product) == 0


# --- release -------------------------------------------------------------------

def test_cancelling_an_unpaid_reserved_order_gives_back_exactly_what_it_took(db, make_user):
    product = _product(db, stock=1)
    order = _order(db, make_user(), [(product, 1)])
    svc.reserve_order_inventory(db, order)
    assert svc.release_order_inventory(db, order, note="cancelled") is True
    assert _stock(db, product) == 1
    # A second release (cancel racing expiry, a re-run sweep) does nothing.
    assert svc.release_order_inventory(db, order, note="again") is False
    assert _stock(db, product) == 1


def test_releasing_the_last_unit_relists_an_auto_hidden_product(db, make_user):
    """Reserving the last unit hides the listing; an abandoned checkout must not leave it hidden."""
    product = _product(db, stock=1)
    order = _order(db, make_user(), [(product, 1)])
    svc.reserve_order_inventory(db, order)
    db.refresh(product)
    assert product.status == "out_of_stock" and product.is_active is False
    svc.release_order_inventory(db, order, note="cancelled")
    db.refresh(product)
    assert product.status == "active" and product.is_active is True and product.stock == 1


def test_release_leaves_a_suspended_product_suspended(db, make_user):
    product = _product(db, stock=1)
    order = _order(db, make_user(), [(product, 1)])
    svc.reserve_order_inventory(db, order)
    product.status = "suspended"
    db.flush()
    svc.release_order_inventory(db, order, note="cancelled")
    db.refresh(product)
    assert product.status == "suspended" and product.stock == 1


def test_a_legacy_unpaid_order_releases_nothing(db, make_user):
    """BIZ-001: the one-off item went 1 -> 2 -> 3 with each cancelled checkout."""
    product = _product(db, stock=1)
    order = _order(db, make_user(), [(product, 1)], inventory_state=None)
    svc.release_order_inventory(db, order, note="cancelled")
    assert _stock(db, product) == 1


def test_a_legacy_paid_order_still_gives_its_stock_back(db, make_user):
    product = _product(db, stock=0)
    order = _order(db, make_user(), [(product, 1)], inventory_state=None, payment_status="paid",
                   status="processing")
    svc.release_order_inventory(db, order, note="cancelled")
    assert _stock(db, product) == 1


def test_the_whole_cancellation_path_does_not_create_stock(db, make_user, monkeypatch):
    """Through `_finalise_cancellation`, the shared cancel path."""
    from app.controllers import order_cancellation_controller as ctrl

    monkeypatch.setattr(ctrl, "_notify", lambda *_a, **_k: None)
    product = _product(db, stock=1)
    shopper = make_user()
    order = _order(db, shopper, [(product, 1)])
    svc.reserve_order_inventory(db, order)
    assert _stock(db, product) == 0

    ctrl._finalise_cancellation(db, order, actor_role="customer", decided_by=shopper)
    assert _stock(db, product) == 1
    assert order.inventory_state == "released"


def test_the_expiry_sweep_releases_once(db, make_user, monkeypatch):
    from app.services import order_expiry_service

    monkeypatch.setattr(order_expiry_service, "_notify", lambda *_a, **_k: None)
    product = _product(db, stock=2)
    order = _order(db, make_user(), [(product, 2)])
    svc.reserve_order_inventory(db, order)
    order.created_at = datetime.now(UTC) - timedelta(days=1)
    db.flush()

    order_expiry_service.expire_unpaid_orders(db)
    order_expiry_service.expire_unpaid_orders(db)
    assert _stock(db, product) == 2


# --- activation and late payments --------------------------------------------------

def test_paying_a_reserved_order_does_not_take_stock_again(db, make_user, monkeypatch):
    from app.controllers import order_controller

    monkeypatch.setattr(order_controller, "_maybe_send_order_payment_confirmation_sms", lambda *a, **k: None)
    monkeypatch.setattr(
        "app.controllers.behavior_controller.record_purchase_events_for_order", lambda *a, **k: None
    )
    product = _product(db, stock=2)
    shopper = make_user()
    order = _order(db, shopper, [(product, 1)])
    svc.reserve_order_inventory(db, order)
    order_controller.activate_order_after_payment(db, shopper, order)
    assert _stock(db, product) == 1
    assert order.status == "processing"


@pytest.mark.parametrize("closed_status", ["cancelled", "expired"])
def test_a_payment_for_a_closed_order_is_refunded_not_activated(db, make_user, monkeypatch, closed_status):
    """BIZ-003."""
    from app.controllers import order_cancellation_controller as ctrl
    from app.controllers import payment_controller
    from app.models.payment import PaymentTransaction

    told: list[str] = []
    monkeypatch.setattr(ctrl, "_notify", lambda _db, uid, **kw: told.append(uid))
    alerts: list = []
    monkeypatch.setattr(payment_controller, "_dispatch_vendor_new_order_alerts",
                        lambda *a, **k: alerts.append(a))

    vendor = make_user()
    product = _product(db, stock=1, vendor=vendor)
    shopper = make_user()
    order = _order(db, shopper, [(product, 1)], status=closed_status, inventory_state="released",
                   payment_status="expired" if closed_status == "expired" else "pending")
    txn = PaymentTransaction(
        order_id=order.id, user_id=shopper.id, provider="simulated",
        reference=f"REF-{uuid.uuid4().hex[:10]}", amount_subunit=10000, status="pending",
    )
    db.add(txn)
    db.flush()
    db.refresh(order)

    payment_controller._apply_successful_payment(db, txn, {"status": "success", "amount": 10000})

    db.refresh(order)
    assert order.status == closed_status
    assert order.payment_status == "paid"
    assert order.refund_status == "pending"
    assert db.scalars(select(OrderRefund).where(OrderRefund.order_id == order.id)).first() is not None
    assert _stock(db, product) == 1          # not taken again
    assert alerts == []                      # vendor never told to ship
    assert told == [shopper.id]              # shopper told about the refund


def test_cancelling_with_a_payment_in_flight_is_immediate():
    """BIZ-002: not a "request" for a vendor to answer."""
    from types import SimpleNamespace

    from app.services.order_state_service import can_request_cancellation

    order = SimpleNamespace(
        cancellation_status=None, status="pending_payment", payment_status="pending",
        vendor_status="pending", packages=[], items=[],
    )
    decision = can_request_cancellation(order, actor_role="customer", payment_attempt_open=True)
    assert decision.allowed and not decision.requires_review


def test_vendors_are_not_told_about_unpaid_cancellations(db, make_user, monkeypatch):
    from app.controllers import order_cancellation_controller as ctrl

    told: list = []
    monkeypatch.setattr(ctrl, "_notify", lambda _db, uid, **kw: told.append(uid))
    vendor = make_user()
    product = _product(db, stock=1, vendor=vendor)
    shopper = make_user()
    order = _order(db, shopper, [(product, 1)])
    svc.reserve_order_inventory(db, order)
    ctrl._finalise_cancellation(db, order, actor_role="customer", decided_by=shopper)
    assert vendor.id not in told
    assert shopper.id in told


# --- flash sales -------------------------------------------------------------------

@pytest.fixture
def flash_event(db):
    from app.models import FlashSaleEvent

    event = FlashSaleEvent(
        slug=f"qa-flash-{uuid.uuid4().hex[:8]}", title="QA flash",
        ends_at=datetime.now(UTC) + timedelta(days=1),
    )
    db.add(event)
    db.flush()
    return event


def _allocation(db, event, product, *, stock_limit=None, max_per_user=None):
    from app.models import FlashSaleEventProduct

    row = FlashSaleEventProduct(
        event_id=event.id, product_id=product.id, flash_sale_price=50,
        stock_limit=stock_limit, max_per_user=max_per_user,
    )
    db.add(row)
    db.flush()
    return row


def test_flash_per_customer_limit_is_enforced(db, make_user, flash_event):
    """BIZ-009: max_per_user=1, two flash units in one order."""
    product = _product(db, stock=10)
    allocation = _allocation(db, flash_event, product, stock_limit=3, max_per_user=1)
    order = _order(db, make_user(), [(product, 2, flash_event.id)])
    with pytest.raises(HTTPException) as caught:
        svc.reserve_order_inventory(db, order)
    assert caught.value.status_code == 409
    assert "limited to 1 per customer" in caught.value.detail
    db.refresh(allocation)
    assert allocation.units_sold == 0


def test_flash_limits_hold_when_the_event_id_arrives_as_a_string(db, make_user, flash_event):
    """Checkout pricing passes the event id as text; the first cut missed every allocation."""
    product = _product(db, stock=10)
    _allocation(db, flash_event, product, max_per_user=1)
    order = _order(db, make_user(), [(product, 3, str(flash_event.id))], persist=False)
    for item in order.items:
        item.flash_sale_event_id = str(flash_event.id)
    with pytest.raises(HTTPException) as caught:
        svc.reserve_order_inventory(db, order)
    assert "limited to 1 per customer" in caught.value.detail


def test_flash_limit_counts_the_shoppers_other_open_orders(db, make_user, flash_event):
    product = _product(db, stock=10)
    _allocation(db, flash_event, product, max_per_user=1)
    shopper = make_user()
    first = _order(db, shopper, [(product, 1, flash_event.id)])
    svc.reserve_order_inventory(db, first)
    second = _order(db, shopper, [(product, 1, flash_event.id)])
    with pytest.raises(HTTPException):
        svc.reserve_order_inventory(db, second)


def test_flash_units_are_reserved_and_released(db, make_user, flash_event):
    product = _product(db, stock=10)
    allocation = _allocation(db, flash_event, product, stock_limit=2)
    order = _order(db, make_user(), [(product, 2, flash_event.id)])
    svc.reserve_order_inventory(db, order)
    db.refresh(allocation)
    assert allocation.units_sold == 2
    late = _order(db, make_user(), [(product, 1, flash_event.id)])
    with pytest.raises(HTTPException) as caught:
        svc.reserve_order_inventory(db, late)
    assert "sold out" in caught.value.detail
    svc.release_order_inventory(db, order, note="cancelled")
    db.refresh(allocation)
    assert allocation.units_sold == 0


# --- vouchers ---------------------------------------------------------------------

def test_unpaid_orders_hold_a_use_against_the_overall_voucher_limit(db, make_user):
    from app.models import Voucher
    from app.services.promotion_service import _counts_for_voucher

    voucher = Voucher(code=f"QA{uuid.uuid4().hex[:8].upper()}", title="QA", usage_limit=1, reward_text="10 off", discount_type="fixed", discount_value=10)
    db.add(voucher)
    db.flush()
    holder = make_user()
    order = _order(db, holder, [(_product(db, stock=5), 1)])
    order.voucher_id = voucher.id
    db.flush()
    overall, mine = _counts_for_voucher(db, voucher.id, make_user().id)
    assert overall == 1   # someone else's unpaid order holds the last use
    assert mine == 0


# --- concurrency -----------------------------------------------------------------

def test_two_checkouts_for_the_last_unit_cannot_both_win(engine):
    """Real separate connections: the row lock serialises them."""
    setup = Session(bind=engine)
    vendor = User(full_name="QA", email=f"qa-c-{uuid.uuid4().hex[:8]}@example.com", role=UserRole.VENDOR)
    buyers = [
        User(full_name="QA", email=f"qa-b-{uuid.uuid4().hex[:8]}@example.com", role=UserRole.CUSTOMER)
        for _ in range(2)
    ]
    setup.add_all([vendor, *buyers])
    setup.flush()
    product = Product(id=f"qa-race-{uuid.uuid4().hex[:10]}", title="Last one", price=100,
                      image_key="qa", stock=1, status="active", is_active=True,
                      vendor_user_id=vendor.id)
    setup.add(product)
    setup.commit()
    product_id, buyer_ids = product.id, [b.id for b in buyers]
    user_ids = [vendor.id, *buyer_ids]
    setup.close()

    results: list[str] = []
    first_has_lock = threading.Event()

    def checkout(index: int):
        session = Session(bind=engine)
        try:
            prod = session.get(Product, product_id)
            order = Order(
                order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=buyer_ids[index],
                subtotal_amount=100, total_amount=100, address_full_name="T", address_phone="0",
                address_street="1", address_city="Accra", address_region="GA",
                payment_type="card", payment_label="Card", status="pending_payment",
            )
            order.items.append(OrderItem(product_id=prod.id, title=prod.title, quantity=1,
                                         unit_price=100, line_total=100))
            session.add(order)
            session.flush()
            if index == 1:
                first_has_lock.wait(5)
            svc.reserve_order_inventory(session, order)
            if index == 0:
                first_has_lock.set()
                time.sleep(0.5)   # hold the lock while the other checkout arrives
            session.commit()
            results.append("ok")
        except HTTPException as exc:
            session.rollback()
            results.append(f"refused {exc.status_code}")
        finally:
            session.close()

    threads = [threading.Thread(target=checkout, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    check = Session(bind=engine)
    try:
        final_stock = check.get(Product, product_id).stock
    finally:
        from app.models.inventory import InventoryMovement

        order_ids = check.scalars(select(Order.id).where(Order.user_id.in_(buyer_ids))).all()
        check.execute(delete(OrderItem).where(OrderItem.order_id.in_(order_ids)))
        check.execute(delete(Order).where(Order.id.in_(order_ids)))
        check.execute(delete(InventoryMovement).where(InventoryMovement.product_id == product_id))
        check.execute(delete(Product).where(Product.id == product_id))
        check.execute(delete(User).where(User.id.in_(user_ids)))
        check.commit()
        check.close()

    assert sorted(results) == ["ok", "refused 409"], results
    assert final_stock == 0
