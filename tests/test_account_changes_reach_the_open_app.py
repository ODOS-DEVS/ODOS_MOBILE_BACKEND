"""An open app learns at once that its owner's shop was approved, turned down,
suspended or restored, instead of at the next launch. Nobody else hears it."""

import uuid

import pytest

from app.controllers.admin.catalog import update_admin_store_status
from app.controllers.admin.people import update_admin_vendor_status
from app.controllers.vendor_controller import approve_vendor_application, reject_vendor_application
from app.models import Store, VendorApplication
from app.models.user import UserRole, VendorStatus
from app.schemas.admin import AdminStoreStatusUpdate, AdminVendorStatusUpdate
from app.services.realtime_service import realtime_manager
from tests.conftest import requires_db

pytestmark = requires_db


@pytest.fixture
def heard(monkeypatch):
    told: list[str] = []
    monkeypatch.setattr(
        realtime_manager,
        "publish_many_user_event_sync",
        lambda ids, kind, _: told.extend(ids) if kind == "account.updated" else None,
    )
    return told


@pytest.fixture
def admin(make_user, monkeypatch):
    monkeypatch.setattr("app.controllers.vendor_controller.send_vendor_application_rejected_email", lambda **_: None)
    monkeypatch.setattr("app.controllers.vendor_controller._dispatch_vendor_application_approved_email", lambda **_: None)
    person = make_user(role="admin")
    person.admin_permission = "super_admin"
    return person


@pytest.fixture
def shop(db, make_user):
    owner = make_user(role="vendor")
    owner.vendor_status = VendorStatus.APPROVED
    store = Store(id=f"store-{uuid.uuid4().hex[:10]}", slug=uuid.uuid4().hex[:12], title="Abena Prints",
                  category="Fashion", image_key="bag", vendor_user_id=owner.id)
    db.add(store)
    db.commit()
    return owner, store


@pytest.mark.parametrize("status", ["suspended", "active"])
def test_a_seller_suspended_or_restored_is_told(db, admin, shop, heard, status):
    owner, _ = shop
    update_admin_vendor_status(db, admin, str(owner.id), AdminVendorStatusUpdate(status=status))
    assert heard == [str(owner.id)]


@pytest.mark.parametrize("status", ["suspended", "active"])
def test_so_is_the_owner_of_a_shop_closed_on_its_own(db, admin, shop, heard, status):
    owner, store = shop
    update_admin_store_status(db, admin, store.id, AdminStoreStatusUpdate(status=status))
    assert heard == [str(owner.id)]


@pytest.mark.parametrize("approve", [True, False])
def test_an_applicant_hears_the_answer(db, admin, make_user, heard, approve):
    applicant = make_user(role=UserRole.CUSTOMER)
    applicant.vendor_status = VendorStatus.PENDING
    application = VendorApplication(
        user_id=applicant.id, business_name="Kente House", store_name="Kente House", business_category="Fashion",
        business_description="Handwoven cloth.", phone_number="0241234567", city="Accra", region="Greater Accra",
        status=VendorStatus.PENDING,
    )
    db.add(application)
    db.commit()
    if approve:
        approve_vendor_application(db, admin, str(application.id))
    else:
        reject_vendor_application(db, admin, str(application.id), "Add a clearer photo of your card.")
    assert heard == [str(applicant.id)]
