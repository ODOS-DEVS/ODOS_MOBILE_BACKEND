"""What the services desk reports as held.

The card showed GH₵0 while a booking sat paid and confirmed for GH₵1,200.
It counted only `completed` bookings, so money was invisible for the whole
period it is most genuinely held: from the moment the customer pays until the
provider says the work is done.
"""

from __future__ import annotations

import uuid

import pytest

from tests.conftest import requires_db

pytestmark = requires_db


@pytest.fixture
def service_for_bookings(db, make_user, make_vendor_wallet):
    from app.models import Store, User
    from app.models.service import Service

    wallet = make_vendor_wallet(balance=0.0)
    vendor = db.get(User, wallet.vendor_user_id)
    customer = make_user(role="customer")

    sfx = uuid.uuid4().hex[:10]
    store = Store(
        id=f"store_{sfx}",
        slug=f"escrow-{sfx}",
        title="Escrow Test Services",
        image_key="stores/e.jpg",
        vendor_user_id=vendor.id,
    )
    store.is_active = True
    store.offerings = ["products", "services"]
    db.add(store)
    db.flush()

    service = Service(
        id=f"svc_{sfx}",
        slug=f"escrow-service-{sfx}",
        store_id=store.id,
        vendor_user_id=vendor.id,
        title="Rewiring",
        status="active",
    )
    db.add(service)
    db.flush()
    return service, customer, vendor


def _booking(db, service, customer, vendor, *, status, paid, released_at=None):
    from datetime import UTC, datetime

    from app.models.service import Booking

    booking = Booking(
        booking_number=f"BKG-{uuid.uuid4().hex[:8].upper()}",
        service_id=service.id,
        store_id=service.store_id,
        provider_user_id=vendor.id,
        customer_user_id=customer.id,
        booking_type="request",
        status=status,
        total_amount=paid or 1200.0,
        base_amount=paid or 1200.0,
        amount_paid=paid,
        payment_status="paid" if paid else "unpaid",
        earnings_released_at=released_at or (datetime.now(UTC) if released_at else None),
    )
    if released_at is None:
        booking.earnings_released_at = None
    db.add(booking)
    db.flush()
    return booking


def _held(db) -> float:
    from app.controllers.admin.services import services_marketplace_overview

    return float(services_marketplace_overview(db)["amount_held_in_escrow"])


@pytest.fixture
def held_delta(db):
    """How much the held total moves across a test.

    The overview sums the whole table, so an absolute assertion would depend
    on whatever else the database happens to hold. The question being asked
    is what *these* bookings contribute.
    """
    before = _held(db)
    return lambda: round(_held(db) - before, 2)


def test_a_paid_confirmed_booking_counts_as_held(db, service_for_bookings, held_delta):
    """The exact shape of the report: paid, confirmed, and showing zero."""
    service, customer, vendor = service_for_bookings
    _booking(db, service, customer, vendor, status="confirmed", paid=1200.0)

    assert held_delta() == pytest.approx(1200.0)


def test_every_stage_before_release_counts(db, service_for_bookings, held_delta):
    service, customer, vendor = service_for_bookings
    for status in ("confirmed", "in_progress", "completed", "disputed"):
        _booking(db, service, customer, vendor, status=status, paid=100.0)

    assert held_delta() == pytest.approx(400.0)


def test_released_money_is_not_held(db, service_for_bookings, held_delta):
    from datetime import UTC, datetime

    service, customer, vendor = service_for_bookings
    _booking(db, service, customer, vendor, status="confirmed", paid=500.0)
    _booking(
        db,
        service,
        customer,
        vendor,
        status="completed",
        paid=900.0,
        released_at=datetime.now(UTC),
    )

    assert held_delta() == pytest.approx(500.0), "paid-out money is not still held"


def test_an_unpaid_booking_holds_nothing(db, service_for_bookings, held_delta):
    service, customer, vendor = service_for_bookings
    _booking(db, service, customer, vendor, status="pending_payment", paid=0.0)

    assert held_delta() == pytest.approx(0.0)
