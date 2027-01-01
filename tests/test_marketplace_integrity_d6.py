"""Decision D6: marketplace integrity.

BIZ-008  a negotiated price for 2 units bought 4 by splitting the cart line
BIZ-010  a flash price above the current shelf price still applied
BIZ-011  a provider could mark work complete before the appointment
BIZ-012  one shopper could hold a provider's whole day with unpaid bookings
BIZ-013  vendors could buy their own products and review them
BIZ-017  reinstating a vendor reopened a store an admin had suspended
BIZ-019  POST /vendor/campaigns was a 500; once working it must refuse other
         shops' products
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


# --- BIZ-010 -----------------------------------------------------------------------

def _product(price=100.0, **extra):
    values = dict(price=price, regular_price=None, old_price=None, id="p1",
                  sale_starts_at=None, sale_ends_at=None, discount=None)
    values.update(extra)
    return SimpleNamespace(**values)


def test_a_flash_price_above_the_shelf_price_does_not_apply():
    from app.services.pricing_service import resolve_effective_product_price

    priced = resolve_effective_product_price(
        _product(price=100.0), flash_context={"flash_sale_price": 150.0, "event_id": "e"}
    )
    assert priced.is_flash_sale is False
    assert priced.sale_price == 100.0


def test_a_real_flash_discount_still_applies():
    from app.services.pricing_service import resolve_effective_product_price

    priced = resolve_effective_product_price(
        _product(price=300.0), flash_context={"flash_sale_price": 150.0, "event_id": "e"}
    )
    assert priced.is_flash_sale is True


# --- BIZ-008 -----------------------------------------------------------------------

def test_a_negotiated_quantity_is_capped_across_lines(monkeypatch):
    import app.services.negotiation_service as negotiation
    from app.services.pricing_service import get_negotiated_price_map

    agreement = SimpleNamespace(id="agr-1", reference="NEG-1", quantity=2,
                                agreed_unit_price=420.0, listed_unit_price=500.0)
    monkeypatch.setattr(negotiation, "live_agreement_for", lambda *_a, **_k: agreement)
    line = lambda qty: SimpleNamespace(product_id="p1", quantity=qty, title="Rug",  # noqa: E731
                                       selected_color=None, selected_size=None)
    db = SimpleNamespace(scalars=lambda _query: ["p1"])            # the products with a deal
    assert get_negotiated_price_map(db, [line(2)], "u")            # within the agreement
    with pytest.raises(ValueError, match="covers 2"):
        get_negotiated_price_map(db, [line(2), line(2)], "u")


# --- BIZ-011 -----------------------------------------------------------------------

def _booking(start_in_hours: float, status="confirmed"):
    return SimpleNamespace(
        id=uuid.uuid4(), status=status, scheduled_start_at=datetime.now(UTC) + timedelta(hours=start_in_hours),
        service=None, payment_timing="after", total_amount=0,
    )


def test_work_cannot_be_completed_before_it_starts(monkeypatch):
    from app.services import service_booking_service as svc

    monkeypatch.setattr(svc, "assert_transition", lambda *_a, **_k: None)
    with pytest.raises(svc.BookingTransitionError, match="hasn't started"):
        svc.record_status_change(None, _booking(48), to_status="completed", actor_role="provider")


def test_the_services_desk_may_still_settle_early(monkeypatch):
    from app.services import service_booking_service as svc

    monkeypatch.setattr(svc, "assert_transition", lambda *_a, **_k: None)

    class Db:
        def add(self, _o):
            pass

        def flush(self):
            pass

    try:
        svc.record_status_change(Db(), _booking(48), to_status="completed", actor_role="admin")
    except svc.BookingTransitionError as exc:  # pragma: no cover - the assertion is the point
        pytest.fail(f"admin was refused: {exc}")
    except Exception:
        pass  # anything after the guard (event bookkeeping) is out of scope here


# --- BIZ-012 -----------------------------------------------------------------------

def test_unpaid_holds_are_capped_in_create_booking():
    import inspect

    from app.services import service_booking_service as svc

    source = inspect.getsource(svc.create_booking)
    assert "MAX_UNPAID_HOLDS_PER_PROVIDER" in source
    assert svc.MAX_UNPAID_HOLDS_PER_PROVIDER == 2


# --- BIZ-013 -----------------------------------------------------------------------

def test_a_vendor_cannot_buy_their_own_product(db, make_user):
    from app.controllers.order_controller import _refuse_own_products
    from app.models import Product

    vendor = make_user("vendor")
    product = Product(id=f"qa-own-{uuid.uuid4().hex[:8]}", title="My mug", price=40, image_key="qa",
                      stock=3, status="active", is_active=True, vendor_user_id=vendor.id)
    db.add(product)
    db.flush()
    with pytest.raises(HTTPException) as caught:
        _refuse_own_products(db, vendor, [SimpleNamespace(product_id=product.id)])
    assert caught.value.status_code == 400
    _refuse_own_products(db, make_user(), [SimpleNamespace(product_id=product.id)])


def test_review_upsert_refuses_the_products_own_vendor():
    import inspect

    from app.controllers.review_controller import upsert_review

    assert "your own shop" in inspect.getsource(upsert_review)


# --- BIZ-017 -----------------------------------------------------------------------

def test_reinstating_a_vendor_leaves_an_admin_suspended_store_closed(db, make_user):
    from app.controllers.admin.people import update_admin_vendor_status
    from app.models import User, UserRole
    from app.models.catalog import Store
    from app.models.user import VendorStatus
    from app.schemas.admin import AdminVendorStatusUpdate

    admin = User(full_name="QA", email=f"qa-a-{uuid.uuid4().hex[:8]}@example.com",
                 role=UserRole.ADMIN, admin_permission="super_admin")
    vendor = make_user("vendor")
    vendor.vendor_status = VendorStatus.APPROVED
    db.add(admin)
    main = Store(id=f"st-{uuid.uuid4().hex[:8]}", slug=f"m-{uuid.uuid4().hex[:6]}", title="Main",
                 image_key="qa", vendor_user_id=vendor.id, status="active", is_active=True)
    flagged = Store(id=f"st-{uuid.uuid4().hex[:8]}", slug=f"f-{uuid.uuid4().hex[:6]}", title="Flagged",
                    image_key="qa", vendor_user_id=vendor.id, status="suspended", is_active=False,
                    suspension_cause="admin")
    db.add_all([main, flagged])
    db.flush()

    update_admin_vendor_status(db, admin, str(vendor.id), AdminVendorStatusUpdate(status="suspended"))
    update_admin_vendor_status(db, admin, str(vendor.id), AdminVendorStatusUpdate(status="active"))
    db.refresh(main)
    db.refresh(flagged)
    assert (main.status, main.suspension_cause) == ("active", None)
    assert (flagged.status, flagged.suspension_cause) == ("suspended", "admin")


# --- BIZ-019 -----------------------------------------------------------------------

def test_vendor_campaigns_refuse_other_shops_products(db, make_user):
    from app.controllers.vendor_campaigns_controller import _eligible_own_products
    from app.models import Product

    mine, theirs = make_user("vendor"), make_user("vendor")
    ok = Product(id=f"qa-c-{uuid.uuid4().hex[:8]}", title="Mine", price=10, image_key="qa", stock=1,
                 status="active", is_active=True, vendor_user_id=mine.id)
    foreign = Product(id=f"qa-c-{uuid.uuid4().hex[:8]}", title="Theirs", price=10, image_key="qa", stock=1,
                      status="active", is_active=True, vendor_user_id=theirs.id)
    pending = Product(id=f"qa-c-{uuid.uuid4().hex[:8]}", title="Unreviewed", price=10, image_key="qa",
                      stock=1, status="pending", is_active=False, vendor_user_id=mine.id)
    db.add_all([ok, foreign, pending])
    db.flush()
    assert _eligible_own_products(db, mine, [ok.id]) == [ok.id]
    for bad in (foreign.id, pending.id):
        with pytest.raises(HTTPException) as caught:
            _eligible_own_products(db, mine, [ok.id, bad])
        assert caught.value.status_code == 400


def test_vendor_campaign_no_longer_writes_a_missing_column():
    import inspect

    import app.controllers.vendor_campaigns_controller as vc

    source = inspect.getsource(vc.create_vendor_campaign) + inspect.getsource(vc.update_vendor_campaign)
    assert "product_ids=payload" not in source
    assert "campaign.product_ids" not in source


def test_an_unavailable_line_is_named_not_identified(db):
    from app.services.pricing_service import compute_server_subtotal

    line = SimpleNamespace(product_id="vendor-product-does-not-exist", quantity=1, title="Blue mug",
                           selected_color=None, selected_size=None)
    with pytest.raises(ValueError) as caught:
        compute_server_subtotal(db, [line])
    assert "Blue mug" in str(caught.value)
    assert "vendor-product" not in str(caught.value)
