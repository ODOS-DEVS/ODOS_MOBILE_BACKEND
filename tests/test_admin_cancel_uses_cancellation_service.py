"""An admin "cancelled" goes through the one cancellation path (BIZ-018).

`PATCH /api/admin/orders/{id}/status {"status": "cancelled"}` used to set the
status itself: a paid order was cancelled with no refund and no restock, and a
delivered, settled order could be "cancelled" with the vendor keeping the money
and the shopper losing the right to return it.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.controllers.admin.commerce import update_admin_order_status
from app.models import Order, OrderRefund, User, UserRole
from app.schemas.admin import AdminOrderStatusUpdate


@pytest.fixture
def super_admin(db):
    user = User(
        full_name="QA Super",
        email=f"qa-super-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.ADMIN,
        admin_permission="super_admin",
    )
    db.add(user)
    db.flush()
    return user


@pytest.fixture
def order_only_admin(db):
    """Holds orders.update (reaches the route) but not orders.cancel."""
    from app.models.admin_rbac import AdminRole, AdminRolePermission, AdminUserRole
    from app.services.admin_rbac_seed import sync_permission_catalogue

    sync_permission_catalogue(db)
    user = User(
        full_name="QA Orders",
        email=f"qa-orders-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.ADMIN,
        admin_permission="rbac",
    )
    role = AdminRole(slug=f"qa-{uuid.uuid4().hex[:8]}", name=f"QA {uuid.uuid4().hex[:6]}",
                     description="", is_system=False, is_active=True)
    db.add_all([user, role])
    db.flush()
    for code in ("orders.view", "orders.update"):
        db.add(AdminRolePermission(role_id=role.id, permission_code=code))
    db.add(AdminUserRole(user_id=user.id, role_id=role.id))
    db.flush()
    return user


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    """No push/realtime fan-out from a unit test."""
    import app.controllers.order_controller as order_controller

    monkeypatch.setattr(order_controller, "_broadcast_order_realtime", lambda *_a, **_k: None)


def _paid(make_order, *, stage: str, status: str = "processing") -> Order:
    order = make_order(total=495.0)
    order.payment_status = "paid"
    order.status = status
    order.vendor_status = stage
    return order


def test_cancelling_a_paid_order_opens_a_refund(db, make_order, super_admin):
    order = _paid(make_order, stage="processing")
    db.flush()

    update_admin_order_status(
        db, super_admin, str(order.id),
        AdminOrderStatusUpdate(status="cancelled", note="Vendor cannot fulfil"),
    )

    db.refresh(order)
    assert order.status == "cancelled"
    assert order.cancellation_status == "completed"
    assert order.refund_status == "pending"
    refunds = db.scalars(select(OrderRefund).where(OrderRefund.order_id == order.id)).all()
    assert len(refunds) == 1
    # The amount is the cancellation service's own quote, not one this route
    # invents -- the point of the fix is that there is one refund calculation.
    from app.services.refund_service import quote_refund

    assert float(refunds[0].amount) == pytest.approx(float(quote_refund(db, order).amount))


@pytest.mark.parametrize(
    "stage,status",
    [("delivered", "delivered"), ("out_for_delivery", "processing")],
)
def test_a_dispatched_or_delivered_order_cannot_be_cancelled(db, make_order, super_admin, stage, status):
    """Those are returns or interceptions, not cancellations."""
    order = _paid(make_order, stage=stage, status=status)
    db.flush()

    with pytest.raises(HTTPException) as caught:
        update_admin_order_status(
            db, super_admin, str(order.id), AdminOrderStatusUpdate(status="cancelled")
        )
    assert caught.value.status_code == 409
    db.refresh(order)
    assert order.status == status
    assert db.scalars(select(OrderRefund).where(OrderRefund.order_id == order.id)).first() is None


def test_cancelling_needs_orders_cancel(db, make_order, order_only_admin):
    order = _paid(make_order, stage="processing")
    db.flush()
    with pytest.raises(HTTPException) as caught:
        update_admin_order_status(
            db, order_only_admin, str(order.id), AdminOrderStatusUpdate(status="cancelled")
        )
    assert caught.value.status_code == 403
    db.refresh(order)
    assert order.status == "processing"
