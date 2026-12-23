"""Decision D2: one cancellation path, and what it leaves behind.

INT-003  an approved whole-order cancel left every vendor package "confirmed",
         so the vendor's list, detail and dashboard disagreed with the order
BIZ-020  suspending a vendor stranded their paid orders: the vendor was locked
         out, nobody was told, and the order sat at processing indefinitely
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models import NotificationEvent, Order, OrderItem, OrderRefund, Product, User, UserRole
from app.models.order import OrderPackage


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.controllers.order_controller as order_controller
    import app.controllers.vendor_controller as vendor_controller
    import app.services.email_service as email_service
    import app.services.sms_service as sms_service

    monkeypatch.setattr(order_controller, "_broadcast_order_realtime", lambda *_a, **_k: None)
    monkeypatch.setattr(vendor_controller, "broadcast_catalog_product_change", lambda *_a, **_k: None)
    monkeypatch.setattr(sms_service, "send_sms", lambda **_k: None)
    sent: list[dict] = []
    monkeypatch.setattr(email_service, "send_admin_suspended_vendor_orders_email", lambda **kw: sent.append(kw))
    return sent


@pytest.fixture
def super_admin(db):
    user = User(full_name="QA Super", email=f"qa-super-{uuid.uuid4().hex[:10]}@example.com",
                role=UserRole.ADMIN, admin_permission="super_admin")
    db.add(user)
    db.flush()
    return user


@pytest.fixture
def vendor(db):
    from app.models.user import VendorStatus

    user = User(full_name="QA Shop", email=f"qa-shop-{uuid.uuid4().hex[:10]}@example.com",
                role=UserRole.VENDOR, vendor_status=VendorStatus.APPROVED)
    db.add(user)
    db.flush()
    return user


def _paid_order(db, make_user, vendor, *, stage="confirmed", stock=4) -> tuple[Order, Product]:
    from app.services.order_reservation_service import reserve_order_inventory

    product = Product(id=f"qa-d2-{uuid.uuid4().hex[:10]}", title="Kente stole", price=150,
                      image_key="qa", stock=stock, status="active", is_active=True,
                      vendor_user_id=vendor.id)
    db.add(product)
    shopper = make_user()
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
        subtotal_amount=150, total_amount=150, address_full_name="T", address_phone="0",
        address_street="1", address_city="Accra", address_region="Greater Accra",
        payment_type="card", payment_label="Card", status="pending_payment",
    )
    order.items.append(OrderItem(product_id=product.id, title=product.title, quantity=1,
                                 unit_price=150, line_total=150, vendor_user_id=vendor.id))
    order.packages.append(OrderPackage(vendor_user_id=vendor.id, package_number=1, vendor_status=stage,
                                       delivery_status="not_dispatched", items_subtotal=150,
                                       discount_share=0, delivery_fee=0, settlement_status="not_eligible"))
    db.add(order)
    db.flush()
    reserve_order_inventory(db, order)
    order.payment_status = "paid"
    order.status = "processing"
    order.vendor_status = stage
    db.flush()
    return order, product


# --- INT-003 -----------------------------------------------------------------------

def test_a_whole_order_cancel_closes_the_vendors_package(db, make_user, vendor, monkeypatch):
    from app.controllers import order_cancellation_controller as ctrl

    monkeypatch.setattr(ctrl, "_notify", lambda *_a, **_k: None)
    order, product = _paid_order(db, make_user, vendor, stage="confirmed", stock=4)
    assert product.stock == 3

    ctrl._finalise_cancellation(db, order, actor_role="customer", decided_by=make_user())

    package = order.packages[0]
    assert package.vendor_status == "cancelled"
    assert package.cancelled_at is not None
    assert order.vendor_status == "cancelled"
    assert order.status == "cancelled"
    # Packages are closed after the release, so the stock still comes back.
    db.refresh(product)
    assert product.stock == 4


def test_the_vendor_order_view_reads_cancelled(db, make_user, vendor, monkeypatch):
    """What the vendor sees, through the same serializer the vendor routes use."""
    from app.controllers import order_cancellation_controller as ctrl
    from app.services.order_package_service import package_for_vendor

    monkeypatch.setattr(ctrl, "_notify", lambda *_a, **_k: None)
    order, _ = _paid_order(db, make_user, vendor)
    ctrl._finalise_cancellation(db, order, actor_role="admin", decided_by=make_user())
    assert package_for_vendor(db, order, vendor.id).vendor_status == "cancelled"


# --- BIZ-020 -----------------------------------------------------------------------

def _suspend(db, admin, vendor):
    from app.controllers.admin.people import update_admin_vendor_status
    from app.schemas.admin import AdminVendorStatusUpdate

    return update_admin_vendor_status(
        db, admin, str(vendor.id), AdminVendorStatusUpdate(status="suspended", reason="Fraud review")
    )


def test_suspending_a_vendor_tells_their_shoppers_and_admins(db, make_user, vendor, super_admin, _quiet):
    order, _ = _paid_order(db, make_user, vendor)

    response = _suspend(db, super_admin, vendor)

    assert response.open_orders == 1
    assert response.open_order_numbers == [order.order_number]
    notices = db.scalars(
        select(NotificationEvent).where(
            NotificationEvent.user_id == order.user_id,
            NotificationEvent.kind == "order_seller_paused",
        )
    ).all()
    assert len(notices) == 1
    assert "full refund" in notices[0].body
    assert any(mail["order_numbers"] == [order.order_number] for mail in _quiet)


def test_resuspending_does_not_notify_again(db, make_user, vendor, super_admin):
    order, _ = _paid_order(db, make_user, vendor)
    _suspend(db, super_admin, vendor)
    _suspend(db, super_admin, vendor)
    count = len(db.scalars(select(NotificationEvent).where(
        NotificationEvent.user_id == order.user_id, NotificationEvent.kind == "order_seller_paused")).all())
    assert count == 1


def test_admins_cancel_and_refund_a_suspended_vendors_orders(db, make_user, vendor, super_admin, monkeypatch):
    from app.controllers import order_cancellation_controller as ctrl
    from app.controllers.admin.people import cancel_suspended_vendor_open_orders

    monkeypatch.setattr(ctrl, "_notify", lambda *_a, **_k: None)
    waiting, product = _paid_order(db, make_user, vendor, stage="confirmed", stock=5)
    on_the_road, _ = _paid_order(db, make_user, vendor, stage="out_for_delivery", stock=5)
    _suspend(db, super_admin, vendor)

    outcome = cancel_suspended_vendor_open_orders(db, super_admin, str(vendor.id))

    assert outcome["cancelled"] == [waiting.order_number]
    assert outcome["left_in_transit"] == [on_the_road.order_number]
    assert outcome["refunds_opened"] == 1
    db.refresh(waiting)
    assert waiting.status == "cancelled"
    assert db.scalars(select(OrderRefund).where(OrderRefund.order_id == waiting.id)).first() is not None
    db.refresh(product)
    assert product.stock == 5


def test_bulk_cancel_is_refused_for_an_active_vendor(db, make_user, vendor, super_admin):
    from app.controllers.admin.people import cancel_suspended_vendor_open_orders

    _paid_order(db, make_user, vendor)
    with pytest.raises(HTTPException) as caught:
        cancel_suspended_vendor_open_orders(db, super_admin, str(vendor.id))
    assert caught.value.status_code == 409


def test_bulk_cancel_route_needs_orders_cancel():
    from app.routes.admin import router

    route = next(r for r in router.routes if getattr(r, "path", "").endswith("/vendors/{vendor_id}/cancel-open-orders"))
    codes: set[str] = set()
    for dep in route.dependant.dependencies:
        closure = getattr(dep.call, "__closure__", None) or ()
        for cell in closure:
            value = cell.cell_contents
            if isinstance(value, tuple) and all(isinstance(v, str) for v in value):
                codes.update(value)
    assert codes == {"orders.cancel"}
