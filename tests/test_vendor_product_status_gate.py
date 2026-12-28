"""A vendor cannot publish a product an admin has not approved (BIZ-014).

The single-product status route always refused `pending -> active`; the bulk
route had its own copy of the rule that only checked stock, so a vendor could
put a never-reviewed product live by sending it through bulk. Both now share
`_apply_vendor_self_service_status`.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.controllers.vendor_controller import (
    _apply_vendor_self_service_status,
    bulk_update_vendor_products,
)


def _product(status: str, stock: int = 5):
    return SimpleNamespace(title="Kente scarf", status=status, stock=stock, is_active=status == "active")


@pytest.mark.parametrize("status", ["pending", "rejected", "suspended"])
def test_unapproved_products_cannot_be_published(status):
    product = _product(status)
    with pytest.raises(HTTPException) as caught:
        _apply_vendor_self_service_status(product, "active")
    assert caught.value.status_code == 400
    assert product.status == status
    assert product.is_active is False


@pytest.mark.parametrize("status", ["hidden", "out_of_stock"])
def test_vendor_hidden_or_sold_out_products_can_be_relisted(status):
    product = _product(status)
    _apply_vendor_self_service_status(product, "active")
    assert product.status == "active" and product.is_active is True


def test_relisting_needs_stock():
    with pytest.raises(HTTPException):
        _apply_vendor_self_service_status(_product("hidden", stock=0), "active")


def test_pending_products_cannot_be_hidden_either():
    """Hiding then re-showing would otherwise launder `pending` into `active`."""
    product = _product("pending")
    with pytest.raises(HTTPException):
        _apply_vendor_self_service_status(product, "hidden")
    assert product.status == "pending"


def test_live_product_stays_live():
    product = _product("active")
    _apply_vendor_self_service_status(product, "active")
    assert product.status == "active"


def test_bulk_route_refuses_to_publish_a_pending_product(db):
    """The reproduction: bulk {status: active} on a pending product."""
    from app.models import User, UserRole
    from app.models.catalog import Product
    from app.models.user import VendorStatus

    vendor = User(
        full_name="QA Vendor",
        email=f"qa-vendor-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.VENDOR,
        vendor_status=VendorStatus.APPROVED,
    )
    db.add(vendor)
    db.flush()
    product = Product(
        id=f"qa-{uuid.uuid4().hex[:12]}",
        title="Never reviewed",
        price=100,
        image_key="qa",
        stock=3,
        status="pending",
        is_active=False,
        vendor_user_id=vendor.id,
    )
    db.add(product)
    db.flush()

    with pytest.raises(HTTPException) as caught:
        bulk_update_vendor_products(db, vendor, product_ids=[product.id], next_status="active")
    assert caught.value.status_code == 400
    db.refresh(product)
    assert product.status == "pending"
    assert product.is_active is False
