"""The provider's queue and the provider's buttons must agree.

`list_provider_bookings` scopes by `store_id` -- a booking belongs to the
store it was made against. `_load_booking_for` decided who a caller was from
`Booking.provider_user_id`, a denormalised copy of `Service.vendor_user_id`
that is nullable. Any listing created by a path that does not set it produces
bookings with a null provider.

Those bookings still appeared in the owner's queue, and every action on them
-- accept, decline, start, complete -- answered 404 "Booking not found."
about a booking displayed on the screen the button was on.

Ownership of the store is the authoritative answer. The column stays as the
fast path; these tests hold the fallback, and hold it closed to everyone who
is not the owner.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

from app.controllers.service_controller import _load_booking_for
from app.models.catalog import Store
from app.models.service import Booking, Service


@pytest.fixture
def setup(db, make_user):
    owner = make_user("vendor")
    customer = make_user()
    suffix = uuid.uuid4().hex[:10]
    store = Store(
        id=f"store_own_{suffix}",
        slug=f"own-{suffix}",
        title="Kofi Auto Works",
        image_key="k.jpg",
        vendor_user_id=owner.id,
        is_active=True,
    )
    store.offerings = ["services"]
    db.add(store)
    service = Service(
        id=f"svc_own_{suffix}",
        slug=f"mech-{suffix}",
        store_id=store.id,
        # Deliberately null: this is the state the bug lived in.
        vendor_user_id=None,
        title="Mobile mechanic",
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
    booking = Booking(
        booking_number=f"BK{uuid.uuid4().hex[:10].upper()}",
        service_id=service.id,
        store_id=store.id,
        provider_user_id=None,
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
    db.add(booking)
    db.flush()
    return booking, owner, customer


def test_the_store_owner_is_the_provider_even_with_no_denormalised_copy(db, setup):
    booking, owner, _ = setup
    assert booking.provider_user_id is None
    loaded, role = _load_booking_for(db, booking.id, owner)
    assert loaded.id == booking.id
    assert role == "provider"


def test_the_customer_is_still_the_customer(db, setup):
    booking, _, customer = setup
    _, role = _load_booking_for(db, booking.id, customer)
    assert role == "customer"


def test_the_denormalised_column_still_works_when_it_is_set(db, setup, make_user):
    """A team member assigned to the job, who does not own the store."""
    booking, _, _ = setup
    worker = make_user("vendor")
    booking.provider_user_id = worker.id
    db.flush()
    _, role = _load_booking_for(db, booking.id, worker)
    assert role == "provider"


def test_another_vendor_is_still_refused(db, setup, make_user):
    """The fallback is store ownership, not "any vendor"."""
    booking, _, _ = setup
    stranger = make_user("vendor")
    with pytest.raises(HTTPException) as exc:
        _load_booking_for(db, booking.id, stranger)
    #: 404, not 403 -- confirming a booking exists to an unrelated caller
    #: leaks that it exists at all.
    assert exc.value.status_code == 404


def test_a_shopper_off_the_street_is_refused(db, setup, make_user):
    booking, _, _ = setup
    with pytest.raises(HTTPException) as exc:
        _load_booking_for(db, booking.id, make_user())
    assert exc.value.status_code == 404


def test_an_ownerless_store_grants_nobody_anything(db, setup, make_user):
    """`vendor_user_id` is nullable on stores too. Null must match nothing."""
    booking, _, _ = setup
    booking.store.vendor_user_id = None
    db.flush()
    with pytest.raises(HTTPException) as exc:
        _load_booking_for(db, booking.id, make_user("vendor"))
    assert exc.value.status_code == 404
