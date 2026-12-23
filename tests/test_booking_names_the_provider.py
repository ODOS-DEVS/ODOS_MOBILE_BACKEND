"""A listing cannot accept a booking.

The customer's booking list read "Maths and science tutoring (JHS/SHS)
accepted — pay within 10 minutes", and the detail panel said "Once Maths and
science tutoring (JHS/SHS) accepts, you pay". `BookingRead` carried
`service_title` and no name for the business behind it, so every sentence
that needed a person reached for the listing.

`provider_name` is the store's title, derived the same way `service_title` is
-- read from the relationship rather than copied onto the row, so a business
that renames itself reads correctly in a customer's history.
"""

from __future__ import annotations

import uuid

import pytest

from app.models.catalog import Store
from app.models.service import Booking, Service
from app.schemas.service import BookingRead


@pytest.fixture
def booking(db, make_user):
    vendor = make_user("vendor")
    customer = make_user()
    suffix = uuid.uuid4().hex[:10]
    store = Store(
        id=f"store_pn_{suffix}",
        slug=f"pn-{suffix}",
        title="Kofi Auto Works",
        image_key="k.jpg",
        vendor_user_id=vendor.id,
        is_active=True,
    )
    store.offerings = ["services"]
    db.add(store)
    service = Service(
        id=f"svc_pn_{suffix}",
        slug=f"mechanic-{suffix}",
        store_id=store.id,
        title="Mobile mechanic — diagnostics and service",
        pricing_model="hourly",
        booking_type="request",
        payment_timing="upfront",
        base_price=120.0,
        currency="GHS",
        status="active",
        buffer_minutes=0,
    )
    db.add(service)
    db.flush()
    row = Booking(
        booking_number=f"BK{uuid.uuid4().hex[:10].upper()}",
        service_id=service.id,
        store_id=store.id,
        customer_user_id=customer.id,
        status="pending_provider",
        booking_type="request",
        timezone_name="Africa/Accra",
        currency="GHS",
        base_amount=240.0,
        addons_amount=0.0,
        total_amount=240.0,
        deposit_amount=0.0,
        amount_paid=0.0,
        commission_rate=0.01,
        commission_amount=2.4,
        provider_net_amount=237.6,
        payment_status="unpaid",
    )
    db.add(row)
    db.flush()
    return row


def test_a_booking_names_the_business_doing_the_work(db, booking):
    assert booking.provider_name == "Kofi Auto Works"
    assert booking.service_title == "Mobile mechanic — diagnostics and service"


def test_the_two_names_are_both_carried_to_the_client(booking):
    read = BookingRead.model_validate(booking, from_attributes=True)
    assert read.provider_name == "Kofi Auto Works"
    assert read.service_title == "Mobile mechanic — diagnostics and service"


def test_a_renamed_business_reads_correctly_in_old_bookings(db, booking):
    """Derived, not copied: the history follows the rename."""
    booking.store.title = "Kofi Auto Works Ltd"
    db.flush()
    db.refresh(booking)
    assert booking.provider_name == "Kofi Auto Works Ltd"
