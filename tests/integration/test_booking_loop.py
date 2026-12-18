"""The booking loop, against real Postgres.

A hands-on test of staging on 18 Dec 2026 found that no service could be
booked and paid end to end. These cover the three guarantees that failure
depended on, and that only a real database can demonstrate:

  1. A service sold as packages cannot be booked without one.
  2. A price in the request body is never consulted.
  3. One click makes one booking, even when the click arrives twice.

The third is the reason this file needs Postgres: `uq_bookings_customer_
idempotency` is a *partial* unique index, which SQLite cannot express and a
fake session does not have at all.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from tests.conftest import requires_db

pytestmark = requires_db


@pytest.fixture
def package_service(db, make_user, make_vendor_wallet):
    """A service sold as a menu: two tiers, no bare rate worth booking."""
    from app.models import Store, User
    from app.models.service import Service, ServicePackage

    wallet = make_vendor_wallet(balance=0.0)
    vendor = db.get(User, wallet.vendor_user_id)
    customer = make_user(role="customer")

    suffix = uuid.uuid4().hex[:10]
    store = Store(
        id=f"store_{suffix}",
        slug=f"loop-store-{suffix}",
        title="Loop Test Services",
        image_key="stores/loop.jpg",
        vendor_user_id=vendor.id,
    )
    # The public catalogue joins the store: a listing is only visible when its
    # shop is live and actually offers services.
    store.is_active = True
    store.offerings = ["products", "services"]
    db.add(store)
    db.flush()

    service = Service(
        id=f"svc_{suffix}",
        slug=f"loop-service-{suffix}",
        store_id=store.id,
        vendor_user_id=vendor.id,
        title="Website build",
        status="active",
        pricing_model="package",
        booking_type="request",
        payment_timing="upfront",
        base_price=1000.0,
    )
    db.add(service)
    db.flush()

    basic = ServicePackage(
        service_id=service.id,
        slug="basic",
        title="Basic",
        price=1500.0,
        is_active=True,
    )
    star = ServicePackage(
        service_id=service.id,
        slug="star",
        title="Star",
        price=3000.0,
        is_active=True,
    )
    db.add_all([basic, star])
    db.flush()
    db.refresh(service)

    return service, customer, basic, star


def _request(service, customer, **overrides):
    from app.services.service_booking_service import BookingRequest

    fields = {
        "service_id": service.id,
        "customer_user_id": customer.id,
        "package_id": None,
    }
    fields.update(overrides)
    return BookingRequest(**fields)


# --- a menu means the menu ------------------------------------------------


class TestPackageIsRequired:
    def test_a_package_service_cannot_be_booked_without_one(
        self, db, package_service
    ):
        """The symptom this came from: the page offered a GH₵1,000 total on a
        listing whose cheapest tier was GH₵1,500, because nothing insisted a
        tier be chosen."""
        from app.services.service_booking_service import BookingError, create_booking

        service, customer, _, _ = package_service

        with pytest.raises(BookingError, match="[Cc]hoose a package"):
            create_booking(db, service, _request(service, customer))

    def test_the_chosen_package_sets_the_price(self, db, package_service):
        from app.services.service_booking_service import create_booking

        service, customer, basic, _ = package_service

        booking = create_booking(
            db, service, _request(service, customer, package_id=str(basic.id))
        )

        assert booking.total_amount == pytest.approx(1500.0)
        assert booking.base_amount == pytest.approx(1500.0)
        # Never the listing's base_price, which is lower than every tier.
        assert booking.total_amount != pytest.approx(service.base_price)

    def test_a_retired_package_is_refused_by_name(self, db, package_service):
        """"No longer offered" and "this service has no menu" are different
        problems, and conflating them sends the customer hunting for an
        option that simply went away."""
        from app.services.service_booking_service import BookingError, create_booking

        service, customer, basic, _ = package_service
        basic.is_active = False
        db.flush()

        with pytest.raises(BookingError, match="no longer offered"):
            create_booking(
                db, service, _request(service, customer, package_id=str(basic.id))
            )

    def test_a_package_from_another_service_is_refused(self, db, package_service):
        from app.services.service_booking_service import BookingError, create_booking

        service, customer, _, _ = package_service

        with pytest.raises(BookingError):
            create_booking(
                db, service, _request(service, customer, package_id=str(uuid.uuid4()))
            )


# --- the client never names a price ---------------------------------------


class TestPriceIsServerComputed:
    def test_a_tampered_price_in_the_payload_is_not_consulted(
        self, db, package_service
    ):
        """`BookingCreate` has no amount field at all, so a client that sends
        one is sending an unknown key. Pydantic drops it and the booking is
        priced from the database either way -- this proves the whole shape of
        the request cannot carry a total."""
        from app.schemas.service import BookingCreate

        service, _, basic, _ = package_service

        payload = BookingCreate.model_validate(
            {
                "package_id": str(basic.id),
                "total_amount": 1.0,
                "base_amount": 1.0,
                "price": 1.0,
                "commission_amount": 0.0,
            }
        )

        for forbidden in ("total_amount", "base_amount", "price", "commission_amount"):
            assert not hasattr(payload, forbidden), (
                f"BookingCreate accepted a client-supplied {forbidden}"
            )

    def test_the_booking_is_priced_from_the_database(self, db, package_service):
        from app.services.service_booking_service import create_booking

        service, customer, _, star = package_service

        booking = create_booking(
            db, service, _request(service, customer, package_id=str(star.id))
        )

        assert booking.total_amount == pytest.approx(3000.0)
        # Commission is the central rate, snapshotted onto the row.
        assert booking.commission_rate == pytest.approx(0.01)
        assert booking.commission_amount == pytest.approx(30.0)
        assert booking.provider_net_amount == pytest.approx(2970.0)


# --- one click, one booking -----------------------------------------------


class TestIdempotency:
    def test_the_same_key_twice_is_refused_by_the_database(self, db, package_service):
        """The partial unique index is the real guarantee. A disabled button
        covers the double tap and nothing else -- a retried request or a
        refreshed payment page arrives as two identical creates."""
        from app.services.service_booking_service import create_booking

        service, customer, basic, _ = package_service
        key = uuid.uuid4().hex

        create_booking(
            db,
            service,
            _request(service, customer, package_id=str(basic.id), idempotency_key=key),
        )
        # `create_booking` flushes, so the index rejects the replay there
        # rather than at a later commit.
        with pytest.raises(IntegrityError):
            create_booking(
                db,
                service,
                _request(
                    service, customer, package_id=str(basic.id), idempotency_key=key
                ),
            )

    def test_the_replay_is_found_and_returned(self, db, package_service):
        from app.services.service_booking_service import (
            create_booking,
            find_by_idempotency_key,
        )

        service, customer, basic, _ = package_service
        key = uuid.uuid4().hex

        first = create_booking(
            db,
            service,
            _request(service, customer, package_id=str(basic.id), idempotency_key=key),
        )
        db.flush()

        found = find_by_idempotency_key(
            db, customer_user_id=customer.id, idempotency_key=key
        )
        assert found is not None
        assert found.id == first.id

    def test_bookings_without_a_key_never_collide(self, db, package_service):
        """Partial index: every booking made before this feature has a null
        key, and they must not collide with each other."""
        from app.services.service_booking_service import create_booking

        service, customer, basic, _ = package_service

        for _ in range(3):
            create_booking(
                db, service, _request(service, customer, package_id=str(basic.id))
            )
        db.flush()  # must not raise

    def test_two_customers_may_use_the_same_key(self, db, package_service, make_user):
        """Keys are client-generated, so one customer's key must never be
        able to match another customer's row."""
        from app.services.service_booking_service import create_booking

        service, customer, basic, _ = package_service
        other = make_user(role="customer")
        key = uuid.uuid4().hex

        create_booking(
            db,
            service,
            _request(service, customer, package_id=str(basic.id), idempotency_key=key),
        )
        create_booking(
            db,
            service,
            _request(service, other, package_id=str(basic.id), idempotency_key=key),
        )
        db.flush()  # must not raise


# --- the date the customer asked for --------------------------------------


class TestPreferredDate:
    def test_a_by_request_booking_keeps_the_date_and_window(
        self, db, package_service
    ):
        """A by-request service has no appointment length, so the calendar
        cannot offer a slot and `scheduled_start_at` stays null. The customer
        still answered "when?", and the vendor's queue said "No time
        scheduled yet" because nothing stored it."""
        from app.services.service_booking_service import create_booking

        service, customer, basic, _ = package_service
        wanted = date.today() + timedelta(days=3)

        booking = create_booking(
            db,
            service,
            _request(
                service,
                customer,
                package_id=str(basic.id),
                preferred_date=wanted,
                preferred_time_window="morning",
            ),
        )
        db.flush()

        assert booking.preferred_date == wanted
        assert booking.preferred_time_window == "morning"
        assert booking.scheduled_start_at is None

    def test_an_unknown_window_is_refused_by_the_database(self, db, package_service):
        from app.services.service_booking_service import create_booking

        service, customer, basic, _ = package_service

        with pytest.raises(IntegrityError):
            create_booking(
                db,
                service,
                _request(
                    service,
                    customer,
                    package_id=str(basic.id),
                    preferred_time_window="whenever",
                ),
            )


# --- slots on a service with no appointment length ------------------------


def test_a_service_with_no_duration_offers_no_slots(db, package_service):
    """Not the same as "fully booked".

    PGL on staging had Mon-Sat hours and showed "Nothing free" on every date,
    because no package carried a duration and the slot generator cannot size
    an appointment it has no length for. The API returning an empty list is
    correct; the client calling this a full diary is not, which is why the
    panel now stops asking when there is nothing to ask for.
    """
    from app.controllers.service_controller import get_service_slots

    service, _, basic, _ = package_service
    assert basic.duration_minutes is None

    slots = get_service_slots(
        db, service.id, day=date.today() + timedelta(days=1), package_id=str(basic.id)
    )
    assert slots == []

# --- a booking must never be confirmed with nothing held -------------------


class TestPaymentCannotBeSkipped:
    """The vendor's "Accept booking" confirmed an unpaid booking outright.

    The state machine permits `pending_provider -> confirmed` because some
    services are settled after the work. On a service sold upfront that same
    move skips payment entirely: the slot is held, the customer is never asked
    to pay, and the provider later marks work complete against an empty
    escrow. BKG-217642 on staging is one of these.
    """

    def test_a_provider_cannot_confirm_an_unpaid_upfront_booking(
        self, db, package_service
    ):
        from app.services.service_booking_service import record_status_change
        from app.services.service_booking_state import BookingTransitionError

        service, customer, basic, _ = package_service
        booking = _booking_awaiting_provider(db, service, customer, basic)

        with pytest.raises(BookingTransitionError, match="not been paid"):
            record_status_change(
                db,
                booking,
                to_status="confirmed",
                actor_role="provider",
                actor_user_id=service.vendor_user_id,
            )
        assert booking.status == "pending_provider"

    def test_the_provider_may_still_accept_and_ask_for_payment(
        self, db, package_service
    ):
        from app.services.service_booking_service import record_status_change

        service, customer, basic, _ = package_service
        booking = _booking_awaiting_provider(db, service, customer, basic)

        record_status_change(
            db,
            booking,
            to_status="pending_payment",
            actor_role="provider",
            actor_user_id=service.vendor_user_id,
        )
        assert booking.status == "pending_payment"

    def test_payment_verification_may_confirm(self, db, package_service):
        """`system` is the one actor that legitimately confirms, because it
        has just taken the money."""
        from app.services.service_booking_service import record_status_change

        service, customer, basic, _ = package_service
        booking = _booking_awaiting_provider(db, service, customer, basic)
        booking.status = "pending_payment"
        booking.amount_paid = 1500.0
        db.flush()

        record_status_change(
            db, booking, to_status="confirmed", actor_role="system"
        )
        assert booking.status == "confirmed"

    def test_a_free_booking_is_still_confirmable(self, db, package_service):
        """A consultation has nothing to pay; the guard must not block it."""
        from app.services.service_booking_service import record_status_change

        service, customer, basic, _ = package_service
        booking = _booking_awaiting_provider(db, service, customer, basic)
        booking.total_amount = 0.0
        db.flush()

        record_status_change(
            db,
            booking,
            to_status="confirmed",
            actor_role="provider",
            actor_user_id=service.vendor_user_id,
        )
        assert booking.status == "confirmed"


def _booking_awaiting_provider(db, service, customer, package):
    from app.services.service_booking_service import create_booking

    booking = create_booking(
        db, service, _request(service, customer, package_id=str(package.id))
    )
    db.flush()
    assert booking.status == "pending_provider"
    assert booking.amount_paid == 0
    return booking
