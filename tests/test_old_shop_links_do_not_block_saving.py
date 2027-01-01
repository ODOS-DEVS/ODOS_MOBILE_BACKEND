"""The website and the app send every shop field back on each save, changed or not."""

from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models import Store, User, UserRole
from app.models.user import VendorStatus

# Typed into the form before links and numbers were checked.
OLD = {"instagram_url": "IG: kofihome", "website_url": "Call us", "phone": "0240000001#2", "email": "kofi?shop"}


@pytest.fixture
def store(db) -> Store:
    seller = User(
        full_name="QA Seller",
        email=f"qa-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.VENDOR,
        vendor_status=VendorStatus.APPROVED,
    )
    db.add(seller)
    db.flush()
    slug = f"qa-{uuid.uuid4().hex[:12]}"
    store = Store(id=slug, slug=slug, title="QA", image_key="qa", vendor_user_id=seller.id, **OLD)
    db.add(store)
    db.flush()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: seller
    yield store
    app.dependency_overrides.clear()


def _save(**changes):
    form = {
        "name": "QA Shop",
        "description": "Mirrors and lamps for the home",
        "category": "Home",
        "region": "Greater Accra",
        "city": "Accra",
        **OLD,
        **changes,
    }
    return TestClient(app).patch("/api/vendor/store", data=form)


def test_a_shop_with_old_links_can_still_change_its_hours(store):
    hours = {"monday": {"open": "08:00", "close": "17:00", "closed": False}}
    answer = _save(business_hours=json.dumps(hours))

    assert answer.status_code == 200, answer.text
    assert store.business_hours["monday"]["open"] == "08:00"
    assert store.instagram_url == OLD["instagram_url"]


@pytest.mark.parametrize(
    "field, value",
    [
        ("website_url", "javascript:alert(1)"),
        ("instagram_url", "IG: someone else"),
        # Old in one field is still new in another.
        ("website_url", OLD["instagram_url"]),
        ("phone", "0240000001#3"),
        ("email", "kofi?other"),
    ],
)
def test_a_new_bad_link_or_contact_is_still_refused(store, field, value):
    answer = _save(**{field: value})

    assert answer.status_code == 422, answer.text
    assert getattr(store, field) == OLD[field]
