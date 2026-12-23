"""The dispute chain, end to end, against real Postgres.

The unit suite proves each piece in isolation with a fake session. What it
cannot prove is the thing that actually matters here: that raising a dispute
*stops the money*, that settling it moves the money exactly once, and that the
partial unique index really does refuse a second open case.

Three guarantees only a real database can show:

  1. `uq_booking_disputes_one_open` is a partial unique index. SQLite has no
     such thing and the fake session has no constraint at all, so neither can
     see a second open dispute being refused.
  2. Settling runs the real escrow release against a real vendor wallet, inside
     a real transaction.
  3. The dispute row and the booking's status move together or not at all.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from tests.conftest import requires_db

pytestmark = requires_db


@pytest.fixture
def disputed_booking(db, make_user, make_vendor_wallet):
    """A paid, completed booking with its hold still unreleased.

    This is the only state a dispute is interesting in: the work is claimed
    done, the money is sitting in treasury, and the grace window is counting
    down towards paying the provider automatically.
    """
    from app.models import Store, User
    from app.models.service import Booking, Service

    # The fixture returns the wallet; the vendor it belongs to comes back
    # through `vendor_user_id`.
    wallet = make_vendor_wallet(balance=0.0)
    vendor = db.get(User, wallet.vendor_user_id)
    customer = make_user(role="customer")

    suffix = uuid.uuid4().hex[:10]
    store = Store(
        id=f"store_{suffix}",
        slug=f"dispute-store-{suffix}",
        title="Dispute Test Electricals",
        image_key="stores/dispute-test.jpg",
        vendor_user_id=vendor.id,
    )
    db.add(store)
    db.flush()

    service = Service(
        id=f"svc_{suffix}",
        slug=f"dispute-service-{suffix}",
        store_id=store.id,
        vendor_user_id=vendor.id,
        title="Socket installation",
    )
    db.add(service)
    db.flush()

    now = datetime.now(UTC)
    booking = Booking(
        booking_number=f"BKG-{suffix.upper()}",
        service_id=service.id,
        store_id=store.id,
        provider_user_id=vendor.id,
        customer_user_id=customer.id,
        booking_type="request",
        status="completed",
        total_amount=400.0,
        base_amount=400.0,
        amount_paid=400.0,
        commission_rate=0.01,
        commission_amount=4.0,
        provider_net_amount=396.0,
        payment_status="paid",
        work_completed_at=now,
        auto_release_at=now + timedelta(hours=48),
    )
    db.add(booking)
    db.flush()

    return booking, customer, vendor, wallet


# --- one live case per booking --------------------------------------------


def test_a_second_open_dispute_is_refused_by_the_database(db, disputed_booking):
    """The partial unique index, which is the real guarantee.

    The service layer checks first and raises something readable, but a race
    between two requests would get past that. This is what catches it.
    """
    from app.models.service import BookingDispute

    booking, customer, _, _ = disputed_booking

    for _ in range(2):
        db.add(
            BookingDispute(
                reference=f"DSP-{uuid.uuid4().hex[:8].upper()}",
                booking_id=booking.id,
                raised_by_user_id=customer.id,
                raised_by_role="customer",
                reason_code="work_incomplete",
                description="Only two of the four sockets were fitted.",
                status="open",
            )
        )

    with pytest.raises(IntegrityError):
        db.flush()


def test_a_settled_case_does_not_block_a_later_one(db, disputed_booking):
    """Partial, not plain: a booking argued over twice is a real sequence,
    and the record of the first has to survive the second."""
    from app.models.service import BookingDispute

    booking, customer, _, _ = disputed_booking

    first = BookingDispute(
        reference=f"DSP-{uuid.uuid4().hex[:8].upper()}",
        booking_id=booking.id,
        raised_by_user_id=customer.id,
        raised_by_role="customer",
        reason_code="work_incomplete",
        description="Only two of the four sockets were fitted.",
        status="resolved",
        resolution="completed",
    )
    db.add(first)
    db.flush()

    db.add(
        BookingDispute(
            reference=f"DSP-{uuid.uuid4().hex[:8].upper()}",
            booking_id=booking.id,
            raised_by_user_id=customer.id,
            raised_by_role="customer",
            reason_code="work_unsatisfactory",
            description="The fourth socket has now failed as well.",
            status="open",
        )
    )
    db.flush()  # must not raise

    assert (
        db.query(BookingDispute).filter(BookingDispute.booking_id == booking.id).count()
        == 2
    )


# --- raising stops the payout ---------------------------------------------


def test_raising_a_dispute_takes_the_booking_out_of_the_sweeper(db, disputed_booking):
    """The whole point. The escrow sweeper pays out `completed` bookings whose
    grace window has elapsed; a disputed one must drop out of that query even
    once its window passes."""
    from app.services.service_booking_service import record_status_change
    from app.services.service_disputes import raise_dispute

    booking, customer, _, _ = disputed_booking
    # Put the window in the past, so only the status can save it.
    booking.auto_release_at = datetime.now(UTC) - timedelta(hours=1)
    db.flush()

    dispute = raise_dispute(
        db,
        booking,
        raised_by_user_id=customer.id,
        raised_by_role="customer",
        reason_code="work_incomplete",
        description="Only two of the four sockets were actually fitted.",
    )
    record_status_change(
        db,
        booking,
        to_status="disputed",
        actor_role="customer",
        actor_user_id=customer.id,
        note=f"Dispute {dispute.reference}",
    )
    db.flush()

    assert booking.status == "disputed"
    assert booking.earnings_released_at is None

    # The sweeper's own query, run against the real database.
    from sqlalchemy import select

    from app.models.service import Booking

    due = db.scalars(
        select(Booking).where(
            Booking.status == "completed",
            Booking.earnings_released_at.is_(None),
            Booking.auto_release_at.is_not(None),
            Booking.auto_release_at <= datetime.now(UTC),
        )
    ).all()

    assert booking.id not in {row.id for row in due}


# --- settling moves the money, once ---------------------------------------


def test_settling_for_the_provider_releases_the_hold_once(db, disputed_booking):
    from app.models.service import BookingDispute
    from app.services.service_disputes import settle
    from app.services.service_escrow import RELEASE_ADMIN, confirm_and_release

    booking, customer, vendor, wallet = disputed_booking
    admin = vendor  # stand-in; the identity is only recorded, not checked here

    dispute = BookingDispute(
        reference=f"DSP-{uuid.uuid4().hex[:8].upper()}",
        booking_id=booking.id,
        raised_by_user_id=customer.id,
        raised_by_role="customer",
        reason_code="work_incomplete",
        description="Only two of the four sockets were fitted.",
        status="open",
    )
    db.add(dispute)
    db.flush()

    # What the admin controller does: move the booking, release, record.
    booking.status = "completed"
    released = confirm_and_release(db, booking, reason=RELEASE_ADMIN)
    settle(
        db,
        dispute,
        resolution="completed",
        note="Photographs show four sockets fitted.",
        resolved_by_user_id=admin.id,
    )
    db.flush()

    assert released == pytest.approx(396.0)
    db.refresh(wallet)
    assert wallet.available_balance == pytest.approx(396.0)
    assert dispute.status == "resolved"
    assert dispute.resolution == "completed"

    # And again: a retry, or the sweeper racing the admin, must not pay twice.
    assert confirm_and_release(db, booking, reason=RELEASE_ADMIN) == 0.0
    db.refresh(wallet)
    assert wallet.available_balance == pytest.approx(396.0)


def test_settling_for_the_customer_leaves_the_money_where_it_is(db, disputed_booking):
    """`cancelled` does not release. The funds stay in treasury for the
    existing refund process rather than a services-specific invention."""
    from app.models.service import BookingDispute
    from app.services.service_disputes import settle

    booking, customer, _, wallet = disputed_booking

    dispute = BookingDispute(
        reference=f"DSP-{uuid.uuid4().hex[:8].upper()}",
        booking_id=booking.id,
        raised_by_user_id=customer.id,
        raised_by_role="customer",
        reason_code="work_not_done",
        description="Nobody ever turned up to do the work.",
        status="open",
    )
    db.add(dispute)
    db.flush()

    settle(
        db,
        dispute,
        resolution="cancelled",
        note="Provider could not show the work was done.",
        resolved_by_user_id=customer.id,
    )
    db.flush()

    db.refresh(wallet)
    assert wallet.available_balance == pytest.approx(0.0)
    assert booking.earnings_released_at is None
    assert dispute.resolution == "cancelled"


# --- evidence survives the round trip --------------------------------------


def test_evidence_from_both_sides_is_stored_and_attributed(db, disputed_booking):
    from app.models.service import BookingDispute
    from app.services.service_disputes import attach_evidence

    booking, customer, vendor, _ = disputed_booking

    dispute = BookingDispute(
        reference=f"DSP-{uuid.uuid4().hex[:8].upper()}",
        booking_id=booking.id,
        raised_by_user_id=customer.id,
        raised_by_role="customer",
        reason_code="work_unsatisfactory",
        description="The work was done badly and one socket sparks.",
        status="open",
    )
    db.add(dispute)
    db.flush()

    attach_evidence(
        db,
        dispute,
        uploaded_by_user_id=customer.id,
        actor_role="customer",
        file_url="https://res.cloudinary.com/odos/sparking-socket.jpg",
        file_kind="image",
        caption="The socket that sparks.",
    )
    attach_evidence(
        db,
        dispute,
        uploaded_by_user_id=vendor.id,
        actor_role="provider",
        file_url="https://res.cloudinary.com/odos/finished-work.jpg",
        file_kind="image",
        caption="All four, finished.",
    )
    db.flush()
    db.refresh(dispute)

    by_role = {item.actor_role: item for item in dispute.evidence}
    assert set(by_role) == {"customer", "provider"}
    assert by_role["customer"].caption == "The socket that sparks."
    assert by_role["provider"].file_url.endswith("finished-work.jpg")
