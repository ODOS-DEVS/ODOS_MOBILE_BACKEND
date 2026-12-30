"""Backend half of Agent 3's UX findings.

UX-001  approving a services-only vendor created empty shopping categories
UX-008  approve/reject responses lacked the applicant's name and email
UX-012  unverified shops were invited to campaigns they cannot join
UX-019  an approved provider lost their trade and was not in the review queue
UX-023  approval published the owner's login email and phone on the storefront
"""

from __future__ import annotations

import uuid

import pytest

from app.models.user import UserRole
from app.models.vendor import VendorApplication, VendorStatus


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.controllers.vendor_controller as vc

    for name in dir(vc):
        if name.startswith("send_") and callable(getattr(vc, name)):
            monkeypatch.setattr(vc, name, lambda *a, **k: None)


@pytest.fixture
def admin(db, make_user):
    user = make_user()
    user.role = UserRole.ADMIN
    user.admin_permission = "super_admin"
    db.flush()
    return user


def _application(db, make_user, *, offerings, category, trades=None):
    user = make_user()
    user.vendor_status = VendorStatus.PENDING
    tag = uuid.uuid4().hex[:6]
    application = VendorApplication(
        user_id=user.id,
        business_name=f"QA {tag}",
        business_category=category,
        business_description="We do good work for good people.",
        phone_number="0244111222",
        whatsapp_number="0244111333",
        region="Greater Accra",
        city="Accra",
        store_name=f"QA Store {tag}",
        status=VendorStatus.PENDING,
        offerings=offerings,
        service_category_ids=trades,
    )
    db.add(application)
    db.flush()
    return user, application


def _service_category(db):
    from app.models.service import ServiceCategory

    tag = uuid.uuid4().hex[:6]
    category = ServiceCategory(id=f"svc-cat-{tag}", slug=f"qa-trade-{tag}", title=f"QA Trade {tag}",
                               is_active=True)
    db.add(category)
    db.flush()
    return category


def test_services_only_approval_creates_no_shopping_category(db, make_user, admin):
    from app.controllers.vendor_controller import approve_vendor_application
    from app.models.catalog import Category

    trade = _service_category(db)
    _, application = _application(db, make_user, offerings=["services"], category=trade.title,
                                   trades=[trade.slug])
    approve_vendor_application(db, admin, str(application.id))
    assert db.query(Category).filter(Category.title == trade.title).count() == 0


def test_approval_carries_the_trade_and_queues_the_provider_review(db, make_user, admin):
    from app.controllers.vendor_controller import approve_vendor_application, get_vendor_store

    trade = _service_category(db)
    user, application = _application(db, make_user, offerings=["services"], category=trade.title,
                                      trades=[trade.slug])
    approve_vendor_application(db, admin, str(application.id))
    store = get_vendor_store(db, user)
    assert store.provider_category_ids == [trade.id]
    assert store.provider_applied_at is not None


def test_approval_does_not_publish_the_owners_contact_details(db, make_user, admin):
    from app.controllers.vendor_controller import approve_vendor_application, get_vendor_store
    from app.schemas.catalog import StoreRead

    user, application = _application(db, make_user, offerings=["products"], category="Ladies Fashion")
    approve_vendor_application(db, admin, str(application.id))
    store = get_vendor_store(db, user)
    assert store.email is None and store.phone is None
    assert store.whatsapp_url is None  # personal WhatsApp number is not copied either
    assert store.contact_public is False


def test_unpublished_contact_details_are_hidden_from_the_public_store():
    from app.schemas.catalog import StoreRead

    fields = {name: None for name, info in StoreRead.model_fields.items() if info.is_required()}
    fields.update(id="s", slug="s", title="S", image_key="bag", status="active", sort_order=0,
                  phone="0244111222", email="owner@example.com", whatsapp_url="0244111333")
    hidden = StoreRead(**{**fields, "contact_public": False})
    assert hidden.phone is None and hidden.email is None and hidden.whatsapp_url is None
    link = StoreRead(**{**fields, "contact_public": False, "whatsapp_url": "https://wa.me/233244111333"})
    assert link.whatsapp_url == "https://wa.me/233244111333"
    # D19: switched on but never saved by the vendor (copied at approval) -> still private.
    legacy = StoreRead(**{**fields, "contact_public": True})
    assert legacy.phone is None and legacy.email is None and legacy.whatsapp_url is None
    from datetime import UTC, datetime

    shown = StoreRead(**{**fields, "contact_public": True, "contact_confirmed_at": datetime.now(UTC)})
    assert shown.phone == "0244111222" and shown.email == "owner@example.com"
    assert "contact_confirmed_at" not in shown.model_dump()


def test_saving_store_settings_confirms_and_exposes_the_stored_contact(db, make_user):
    import asyncio

    from app.controllers.vendor_controller import serialize_vendor_store, update_vendor_store
    from app.models import Store, VendorStatus

    vendor = make_user("vendor")
    vendor.vendor_status = VendorStatus.APPROVED
    store = Store(id=f"st-d19-{uuid.uuid4().hex[:8]}", slug=f"d19-{uuid.uuid4().hex[:8]}", title="D19",
                  image_key="qa", vendor_user_id=vendor.id, status="active", is_active=True,
                  phone="0244000111", email="owner@example.com", contact_public=True)
    db.add(store)
    db.flush()
    before = serialize_vendor_store(store)
    # Settings show the stored values, copied ones included, so they can be checked.
    assert (before.phone, before.email, before.contact_confirmed_at) == ("0244000111", "owner@example.com", None)

    after = asyncio.run(update_vendor_store(
        db, vendor, name="D19", description="Bags and shoes", category="Fashion", audience_slugs=None, market_id=None,
        location=None, phone="0244000222", latitude=None, longitude=None, instagram_url=None,
        facebook_url=None, tiktok_url=None, twitter_url=None, whatsapp_url=None, website_url=None,
        region="Greater Accra", city="Accra", logo_image=None, banner_image=None, email="",
    ))
    assert after.phone == "0244000222" and after.email is None
    assert after.contact_confirmed_at is not None


def test_approve_and_reject_responses_name_the_applicant(db, make_user, admin):
    from app.controllers.vendor_controller import admin_application_item, approve_vendor_application

    user, application = _application(db, make_user, offerings=["products"], category="Ladies Fashion")
    item = admin_application_item(approve_vendor_application(db, admin, str(application.id)))
    assert item.full_name == user.full_name
    assert item.email == user.email


def test_only_vendors_who_can_join_are_invited_to_campaigns(db, make_user):
    from app.controllers.campaign_controller import eligible_vendor_ids
    from app.models.catalog import Store

    def vendor_with_store(verification, offerings):
        user = make_user("vendor")
        user.vendor_status = VendorStatus.APPROVED
        tag = uuid.uuid4().hex[:6]
        db.add(Store(id=f"st-{tag}", slug=f"st-{tag}", title=f"St {tag}", image_key="bag",
                     vendor_user_id=user.id, status="active", is_active=True,
                     verification_status=verification, offerings=offerings))
        db.flush()
        return user.id

    verified = vendor_with_store("verified", ["products"])
    unverified = vendor_with_store("unverified", ["products"])
    services_only = vendor_with_store("verified", ["services"])
    ids = set(eligible_vendor_ids(db))
    assert verified in ids
    assert unverified not in ids
    assert services_only not in ids


def test_every_store_change_clears_its_cache_by_id_and_every_slug(db, make_user, monkeypatch):
    """UX-029: an admin status change or a rename left the slug-keyed page cached."""
    from app.core import cache
    from app.models import Store

    vendor = make_user("vendor")
    store = Store(id=f"st-c-{uuid.uuid4().hex[:8]}", slug=f"old-{uuid.uuid4().hex[:6]}", title="C",
                  image_key="qa", vendor_user_id=vendor.id, status="active", is_active=True)
    db.add(store)
    db.flush()
    db.info.pop("changed_store_cache_keys", None)
    old_slug = store.slug

    store.slug = f"new-{uuid.uuid4().hex[:6]}"
    store.status = "suspended"
    db.flush()

    cleared = []
    monkeypatch.setattr(cache, "cache_delete", lambda key: cleared.append(key))
    monkeypatch.setattr(cache, "invalidate_catalog_stores", lambda: None)
    cache._invalidate_changed_stores(db)
    assert {f"catalog:store:{store.id}", f"catalog:store:{old_slug}", f"catalog:store:{store.slug}"} <= set(cleared)
