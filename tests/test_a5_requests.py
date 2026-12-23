"""Agent 5 contract requests A5-R2, A5-R5, A5-R7."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.models import NotificationEvent


def _product(db, make_user, status="active"):
    from app.models import Product, Store, VendorStatus

    vendor = make_user("vendor")
    vendor.vendor_status = VendorStatus.APPROVED
    store = Store(id=f"st-a5-{uuid.uuid4().hex[:8]}", slug=f"a5-{uuid.uuid4().hex[:8]}", title="A5 shop",
                  image_key="qa", vendor_user_id=vendor.id, status="active", is_active=True)
    db.add(store)
    db.flush()
    product = Product(id=f"qa-a5-{uuid.uuid4().hex[:8]}", title="Kente scarf", price=200, image_key="qa",
                      stock=5, status=status, is_active=status == "active", vendor_user_id=vendor.id,
                      store_id=store.id)
    db.add(product)
    db.flush()
    return product, vendor


# --- A5-R2 ---------------------------------------------------------------------

def _agreement(db, product, vendor, customer, status="accepted", price=140):
    from app.models.negotiation import NegotiationAgreement, PriceNegotiation

    neg = PriceNegotiation(reference=f"NEG-{uuid.uuid4().hex[:8]}", product_id=product.id,
                           store_id=product.store_id, vendor_user_id=vendor.id, customer_user_id=customer.id,
                           listed_unit_price=200, status="agreed")
    db.add(neg)
    db.flush()
    row = NegotiationAgreement(reference=f"AGR-{uuid.uuid4().hex[:8]}", negotiation_id=neg.id,
                               product_id=product.id, vendor_user_id=vendor.id, customer_user_id=customer.id,
                               listed_unit_price=200, agreed_unit_price=price, quantity=1, status=status,
                               expires_at=datetime.now(UTC) + timedelta(hours=1))
    db.add(row)
    db.flush()
    return row


def test_someone_elses_agreed_price_says_so(db, make_user):
    from app.controllers.order_controller import _why_the_price_differs

    product, vendor = _product(db, make_user)
    owner, other = make_user(), make_user()
    _agreement(db, product, vendor, owner)
    item = SimpleNamespace(product_id=product.id, unit_price=140)
    assert "isn't available to this account" in _why_the_price_differs(db, other, item, None)


def test_a_used_agreement_says_so(db, make_user):
    from app.controllers.order_controller import _why_the_price_differs

    product, vendor = _product(db, make_user)
    owner = make_user()
    _agreement(db, product, vendor, owner, status="used")
    item = SimpleNamespace(product_id=product.id, unit_price=140)
    assert "already been used" in _why_the_price_differs(db, owner, item, None)


def test_a_real_price_change_keeps_the_generic_sentence(db, make_user):
    from app.controllers.order_controller import _why_the_price_differs

    product, _vendor = _product(db, make_user)
    item = SimpleNamespace(product_id=product.id, unit_price=180)
    assert _why_the_price_differs(db, make_user(), item, None).startswith("Some item prices changed")


# --- A5-R5 ---------------------------------------------------------------------

def _moderate(db, product, status, reason=None):
    from app.controllers.admin.products import _tell_vendor_about_moderation

    _tell_vendor_about_moderation(db, product, "pending", SimpleNamespace(status=status, reason=reason))
    db.flush()


def test_approval_and_rejection_reach_the_vendor(db, make_user):
    from sqlalchemy import select

    product, vendor = _product(db, make_user, status="pending")
    _moderate(db, product, "active")
    _moderate(db, product, "hidden", reason="Photos show a different item")
    events = db.scalars(select(NotificationEvent).where(NotificationEvent.user_id == vendor.id)).all()
    kinds = {e.kind: e for e in events}
    assert set(kinds) >= {"vendor_product_approved", "vendor_product_rejected"}
    assert kinds["vendor_product_rejected"].route_type == "vendor_product"
    assert kinds["vendor_product_rejected"].route_target_id == product.id
    assert "Photos show a different item" in kinds["vendor_product_rejected"].body


def test_a_non_pending_status_change_sends_nothing(db, make_user):
    from sqlalchemy import func, select

    from app.controllers.admin.products import _tell_vendor_about_moderation

    product, vendor = _product(db, make_user)
    _tell_vendor_about_moderation(db, product, "active", SimpleNamespace(status="hidden", reason=None))
    db.flush()
    assert db.scalar(select(func.count()).select_from(NotificationEvent)
                     .where(NotificationEvent.user_id == vendor.id)) == 0


# --- A5-R7 ---------------------------------------------------------------------

def test_the_simulated_page_names_the_local_environment(monkeypatch):
    from app.core.config import settings
    from app.routes import payments

    monkeypatch.setattr(payments, "_require_simulation", lambda: None)
    monkeypatch.setattr(settings, "sentry_environment", "local", raising=False)
    page = payments.simulated_checkout_page("ref<script>").body.decode()
    assert ">Local<" in page and ">Staging<" not in page
    assert "<script>" not in page


# --- backlog: suspension cause visible to admins -------------------------------

def test_admin_store_read_says_why_a_store_is_suspended(db, make_user):
    from app.controllers.admin.catalog import _serialize_store

    product, _vendor = _product(db, make_user)
    from app.models import Store

    store = db.get(Store, product.store_id)
    store.status, store.suspension_cause = "suspended", "vendor_suspension"
    assert _serialize_store(store).suspension_cause == "vendor_suspension"
    store.status = "active"
    assert _serialize_store(store).suspension_cause is None


# --- backlog: admin-hidden vs vendor-hidden ------------------------------------

def test_a_vendor_cannot_reshow_what_an_admin_hid(db, make_user):
    import pytest
    from fastapi import HTTPException

    from app.controllers.vendor_controller import _apply_vendor_self_service_status

    product, _vendor = _product(db, make_user)
    product.status, product.is_active, product.hidden_by = "hidden", False, "admin"
    with pytest.raises(HTTPException):
        _apply_vendor_self_service_status(product, "active")
    assert product.status == "hidden"


def test_a_vendor_can_reshow_what_they_hid(db, make_user):
    from app.controllers.vendor_controller import _apply_vendor_self_service_status

    product, _vendor = _product(db, make_user)
    _apply_vendor_self_service_status(product, "hidden")
    assert product.hidden_by == "vendor"
    _apply_vendor_self_service_status(product, "active")
    assert product.status == "active" and product.hidden_by is None


# --- A5-R8 ---------------------------------------------------------------------

def test_server_money_text_uses_one_format():
    from app.services.money_text import cedis

    assert cedis(1500.5) == "GH₵1,500.50"
    assert cedis(169) == "GH₵169.00"
    assert cedis(None) == "GH₵0.00"
    assert cedis(-2.005) == "-GH₵2.01"


def test_no_notification_writes_ghs_any_more():
    import pathlib
    import re

    offenders = []
    for path in pathlib.Path("app").rglob("*.py"):
        if path.name in {"sms_service.py", "email_marketing_service.py"}:
            continue
        if re.search(r'GHS \{', path.read_text()):
            offenders.append(str(path))
    assert offenders == []
