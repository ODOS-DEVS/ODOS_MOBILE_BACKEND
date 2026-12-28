"""Decision D17: the admin status change obeys the fulfilment ladder.

Marking an undispatched order delivered settled vendors for goods nobody
shipped. It now takes the explicit, audited force-deliver endpoint.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

from app.controllers.admin.commerce import force_deliver_admin_order, update_admin_order_status
from app.models import User, UserRole
from app.schemas.admin import AdminOrderStatusUpdate


@pytest.fixture
def super_admin(db):
    user = User(full_name="QA Super", email=f"qa-super-{uuid.uuid4().hex[:10]}@example.com",
                role=UserRole.ADMIN, admin_permission="super_admin")
    db.add(user)
    db.flush()
    return user


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.controllers.order_controller as order_controller

    monkeypatch.setattr(order_controller, "_broadcast_order_realtime", lambda *_a, **_k: None)


def _paid(make_order, stage):
    order = make_order(total=120.0)
    order.payment_status, order.status, order.vendor_status = "paid", "processing", stage
    return order


def test_delivered_on_an_undispatched_order_is_refused(db, make_order, super_admin):
    order = _paid(make_order, "processing")
    db.flush()
    with pytest.raises(HTTPException) as caught:
        update_admin_order_status(db, super_admin, str(order.id),
                                  AdminOrderStatusUpdate(status="delivered", note="Customer called"))
    assert caught.value.status_code == 409
    db.refresh(order)
    assert order.vendor_status == "processing"


def test_force_deliver_needs_a_permission_and_completes(db, make_order, super_admin):
    order = _paid(make_order, "processing")
    db.flush()
    # The override passes the dispatch check the ordinary route enforces.
    result = force_deliver_admin_order(db, super_admin, str(order.id), "Customer confirmed receipt by phone")
    assert result.order_number == order.order_number


def test_force_deliver_is_refused_without_orders_cancel(db, make_order):
    from app.models.admin_rbac import AdminRole, AdminRolePermission, AdminUserRole
    from app.services.admin_rbac_seed import sync_permission_catalogue

    sync_permission_catalogue(db)
    user = User(full_name="QA Orders", email=f"qa-o-{uuid.uuid4().hex[:10]}@example.com",
                role=UserRole.ADMIN, admin_permission="rbac")
    role = AdminRole(slug=f"qa-{uuid.uuid4().hex[:8]}", name=f"QA {uuid.uuid4().hex[:6]}", description="",
                     is_system=False, is_active=True)
    db.add_all([user, role])
    db.flush()
    for code in ("orders.view", "orders.update"):
        db.add(AdminRolePermission(role_id=role.id, permission_code=code))
    db.add(AdminUserRole(user_id=user.id, role_id=role.id))
    order = _paid(make_order, "processing")
    db.flush()
    with pytest.raises(HTTPException) as caught:
        force_deliver_admin_order(db, user, str(order.id), "Customer confirmed receipt by phone")
    assert caught.value.status_code == 403
