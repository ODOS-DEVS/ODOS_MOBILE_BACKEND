"""SEC-005: a vendor's open order numbers are shown only to admins who may read orders."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.controllers.admin.people import _order_numbers_if_allowed
from app.models import User, UserRole


def _admin(db, codes):
    from app.models.admin_rbac import AdminRole, AdminRolePermission, AdminUserRole
    from app.services.admin_rbac_seed import sync_permission_catalogue

    sync_permission_catalogue(db)
    user = User(full_name="QA", email=f"qa-{uuid.uuid4().hex[:10]}@example.com", role=UserRole.ADMIN,
                admin_permission="rbac")
    role = AdminRole(slug=f"qa-{uuid.uuid4().hex[:8]}", name=f"QA {uuid.uuid4().hex[:6]}", description="",
                     is_system=False, is_active=True)
    db.add_all([user, role])
    db.flush()
    for code in codes:
        db.add(AdminRolePermission(role_id=role.id, permission_code=code))
    db.add(AdminUserRole(user_id=user.id, role_id=role.id))
    db.flush()
    return user


ORDERS = [SimpleNamespace(order_number="ORD-1"), SimpleNamespace(order_number="ORD-2")]


def test_a_vendors_only_admin_gets_no_order_numbers(db):
    assert _order_numbers_if_allowed(db, _admin(db, ["vendors.view"]), ORDERS) == []


def test_an_orders_admin_gets_them(db):
    assert _order_numbers_if_allowed(db, _admin(db, ["vendors.view", "orders.view"]), ORDERS) == ["ORD-1", "ORD-2"]


def test_super_admin_gets_them(db):
    user = User(full_name="S", email=f"s-{uuid.uuid4().hex[:8]}@example.com", role=UserRole.ADMIN,
                admin_permission="super_admin")
    db.add(user)
    db.flush()
    assert _order_numbers_if_allowed(db, user, ORDERS) == ["ORD-1", "ORD-2"]
