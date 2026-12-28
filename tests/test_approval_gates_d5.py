"""Decision D5: approval gates are server-side and complete.

BIZ-015  a vendor approved for services only could create products
BIZ-016  editing an approved service published the edit with no review, and
         pause -> edit -> un-pause skipped review entirely
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.controllers import service_controller as sc
from app.controllers.vendor_controller import _require_product_offering
from app.models.catalog import Store
from app.models.service import Service


# --- BIZ-015 ---------------------------------------------------------------------

def test_a_services_only_shop_cannot_create_products():
    with pytest.raises(HTTPException) as caught:
        _require_product_offering(SimpleNamespace(offerings=["services"]))
    assert caught.value.status_code == 403
    assert "services only" in caught.value.detail


@pytest.mark.parametrize("offerings", [["products"], ["products", "services"], None])
def test_product_shops_hybrids_and_legacy_stores_still_can(offerings):
    _require_product_offering(SimpleNamespace(offerings=offerings))


def test_create_route_consults_the_gate():
    import inspect

    from app.controllers.vendor_controller import create_vendor_product

    assert "_require_product_offering(store)" in inspect.getsource(create_vendor_product)


# --- BIZ-016 ---------------------------------------------------------------------

class _FakeDb:
    def __init__(self, store, service):
        self.store, self.service = store, service

    def get(self, model, _pk):
        return self.store if model is Store else self.service

    def scalar(self, _stmt):
        return self.service

    def commit(self):
        pass

    def refresh(self, _obj):
        pass


def _listing(status: str) -> tuple[_FakeDb, Service]:
    store = Store(id="store-qa", provider_verification="verified", offerings=["services"])
    service = Service(id="svc_qa", slug="qa", store_id=store.id, title="House cleaning",
                      description="Two cleaners, three hours", status=status, base_price=200)
    return _FakeDb(store, service), service


class _Write(SimpleNamespace):
    def model_dump(self, exclude_unset=True):
        return dict(self.__dict__)


@pytest.fixture(autouse=True)
def _owned(monkeypatch):
    monkeypatch.setattr(sc, "_owned_service", lambda db, _sid, _user, **_kw: db.service)
    monkeypatch.setattr(sc, "_require_known_category", lambda *_a, **_k: None)


@pytest.mark.parametrize("status", ["active", "paused"])
def test_editing_reviewed_content_returns_the_listing_to_review(status):
    db, service = _listing(status)
    sc.update_provider_service(db, service.id, _Write(title="WhatsApp 0244000000 to pay cash"), None)
    assert service.status == "pending_review"


def test_a_price_change_keeps_the_listing_live():
    db, service = _listing("active")
    sc.update_provider_service(db, service.id, _Write(base_price=250), None)
    assert service.status == "active"


def test_pause_edit_unpause_no_longer_skips_review():
    """The exact BIZ-016 path."""
    db, service = _listing("active")
    sc.set_service_status(db, service.id, "paused", None)
    sc.update_provider_service(db, service.id, _Write(description="Pay cash to 024..."), None)
    sc.set_service_status(db, service.id, "pending_review", None)
    assert service.status == "pending_review"


def test_unpausing_an_unedited_listing_is_still_immediate():
    db, service = _listing("paused")
    sc.set_service_status(db, service.id, "pending_review", None)
    assert service.status == "active"


def test_a_draft_stays_a_draft_when_edited():
    db, service = _listing("draft")
    sc.update_provider_service(db, service.id, _Write(title="Deep cleaning"), None)
    assert service.status == "draft"


# --- D18: re-review means not live (BIZ-016 bypasses) ---------------------------

def test_a_listing_waiting_for_review_cannot_be_paused_into_going_live():
    db, service = _listing("pending_review")
    with pytest.raises(HTTPException):
        sc.set_service_status(db, service.id, "paused", None)
    assert service.status == "pending_review"


class _ChildDb(_FakeDb):
    def add(self, _obj):
        pass


@pytest.mark.parametrize("status", ["active", "paused"])
def test_new_package_or_addon_text_goes_back_to_review(status):
    from app.schemas.service import ServiceAddonWrite, ServicePackageWrite

    db, service = _listing(status)
    db.__class__ = _ChildDb
    service.packages, service.addons = [], []
    sc.create_service_package(db, service.id, ServicePackageWrite(title="R2 pkg - WhatsApp 0244000000", price=1), None)
    assert service.status == "pending_review"

    db, service = _listing(status)
    db.__class__ = _ChildDb
    service.packages, service.addons = [], []
    sc.create_service_addon(db, service.id, ServiceAddonWrite(title="pay me direct 0244000000", price=1), None)
    assert service.status == "pending_review"


def test_a_price_only_package_edit_keeps_the_listing_live():
    from app.models.service import ServicePackage
    from app.schemas.service import ServicePackageWrite

    db, service = _listing("active")
    package = ServicePackage(id="pkg1", service_id=service.id, slug="basic", title="Basic", description=None,
                             price=100, inclusions=[], min_quantity=1, is_active=True, sort_order=0)
    service.packages = [package]
    sc.update_service_package(db, service.id, "pkg1",
                              ServicePackageWrite(title="Basic", price=120), None)
    assert service.status == "active"
    sc.update_service_package(db, service.id, "pkg1",
                              ServicePackageWrite(title="Basic - call 0244000000", price=120), None)
    assert service.status == "pending_review"


# --- D24: review is a one-way gate (BIZ-016 round 3) ----------------------------

@pytest.mark.parametrize("status", ["draft", "archived", "pending_review"])
def test_only_a_live_listing_can_be_paused(status):
    db, service = _listing(status)
    with pytest.raises(HTTPException):
        sc.set_service_status(db, service.id, "paused", None)
    assert service.status == status


def test_draft_laundering_never_reaches_active():
    db, service = _listing("pending_review")
    sc.set_service_status(db, service.id, "draft", None)
    with pytest.raises(HTTPException):
        sc.set_service_status(db, service.id, "paused", None)
    sc.set_service_status(db, service.id, "pending_review", None)
    assert service.status == "pending_review"


def test_service_areas_are_reviewed():
    db, service = _listing("active")
    service.service_areas = ["Accra"]
    sc.update_provider_service(db, service.id, _Write(service_areas=["Accra", "PAY CASH ONLY 0244000000"]), None)
    assert service.status == "pending_review"


# --- D27: listing edits and status changes serialise (BIZ-044) -----------------

def test_reviewed_edits_and_status_changes_lock_the_listing():
    import inspect

    for fn in (sc.update_provider_service, sc.set_service_status, sc.create_service_package,
               sc.update_service_package, sc.create_service_addon, sc.update_service_addon):
        assert "lock=True" in inspect.getsource(fn), fn.__name__
    # _owned_service is monkeypatched in this module; read the real source.
    source = open(sc.__file__).read().split("def _owned_service", 1)[1].split("\ndef ", 1)[0]
    assert "with_for_update" in source
