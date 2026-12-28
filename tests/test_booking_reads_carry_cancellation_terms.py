"""A5-R10: every booking read carries the terms the booking was made under.

D25 copies the listing's cancellation terms onto the booking, and the refund
is worked out from that copy. A cancel preview that read the listing instead
would quote a refund the API will not pay once the provider changes the terms,
so the customer, provider and admin booking reads all expose the copy.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.auth import get_current_user, get_optional_current_user
from app.models.catalog import Store
from app.models.service import Booking, Service

TERMS = {"cancellation_free_hours": 24, "cancellation_fee_percent": 50}


@pytest.fixture
def client_as(db):
    from app.main import app

    def _client(user):
        def _current_user():
            if user is None:
                raise HTTPException(status_code=401, detail="Not authenticated")
            return user

        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = _current_user
        app.dependency_overrides[get_optional_current_user] = lambda: user
        return TestClient(app, raise_server_exceptions=True)

    yield _client
    for dep in (get_db, get_current_user, get_optional_current_user):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture
def booking(db, make_user):
    provider, customer = make_user("vendor"), make_user()
    suffix = uuid.uuid4().hex[:10]
    store = Store(id=f"st_r10_{suffix}", slug=f"r10-{suffix}", title="R10 Works", image_key="k.jpg",
                  vendor_user_id=provider.id, is_active=True)
    store.offerings = ["services"]
    # The listing's terms have moved on since the booking was made.
    service = Service(id=f"svc_r10_{suffix}", slug=f"r10-{suffix}", store_id=store.id,
                      vendor_user_id=provider.id, title="Rewiring", pricing_model="fixed",
                      booking_type="instant", payment_timing="upfront", base_price=250, currency="GHS",
                      status="active", buffer_minutes=0, lead_time_hours=2, max_advance_days=60,
                      cancellation_free_hours=48, cancellation_fee_percent=100)
    db.add_all([store, service])
    db.flush()
    row = Booking(
        booking_number=f"BK{uuid.uuid4().hex[:10].upper()}", service_id=service.id, store_id=store.id,
        provider_user_id=provider.id, customer_user_id=customer.id, status="confirmed",
        booking_type="instant", currency="GHS", base_amount=250.0, addons_amount=0.0, total_amount=250.0,
        deposit_amount=0.0, amount_paid=250.0, commission_rate=0.01, commission_amount=2.5,
        provider_net_amount=247.5, payment_status="paid",
        scheduled_start_at=datetime.now(UTC) + timedelta(days=3), **TERMS,
    )
    db.add(row)
    db.flush()
    return provider, customer, row


def _terms(payload):
    return {key: payload[key] for key in TERMS}


def test_the_customer_reads_the_bookings_own_terms(client_as, booking):
    _, customer, row = booking
    client = client_as(customer)
    detail = client.get(f"/api/bookings/{row.id}")
    assert detail.status_code == 200, detail.text
    assert _terms(detail.json()) == TERMS
    listed = client.get("/api/bookings")
    assert listed.status_code == 200, listed.text
    [mine] = [b for b in listed.json() if b["id"] == str(row.id)]
    assert _terms(mine) == TERMS


def test_the_provider_reads_the_bookings_own_terms(client_as, booking):
    provider, _, row = booking
    client = client_as(provider)
    detail = client.get(f"/api/bookings/{row.id}")
    assert detail.status_code == 200, detail.text
    assert _terms(detail.json()) == TERMS
    listed = client.get("/api/vendor/services/bookings/all")
    assert listed.status_code == 200, listed.text
    [theirs] = [b for b in listed.json() if b["id"] == str(row.id)]
    assert _terms(theirs) == TERMS


def test_the_admin_reads_the_bookings_own_terms(client_as, db, make_user, booking):
    from app.services.admin_rbac import SUPER_ADMIN_FLAG

    _, _, row = booking
    admin = make_user("admin")
    admin.admin_permission = SUPER_ADMIN_FLAG
    db.flush()
    listed = client_as(admin).get(
        "/api/admin/services/bookings", params={"store_id": row.store_id})
    assert listed.status_code == 200, listed.text
    [seen] = [b for b in listed.json() if b["id"] == str(row.id)]
    assert _terms(seen) == TERMS


def test_a_booking_from_before_the_snapshot_reads_as_no_terms(client_as, db, booking):
    _, customer, row = booking
    row.cancellation_free_hours = row.cancellation_fee_percent = None
    db.flush()
    detail = client_as(customer).get(f"/api/bookings/{row.id}")
    assert _terms(detail.json()) == {"cancellation_free_hours": None, "cancellation_fee_percent": None}
