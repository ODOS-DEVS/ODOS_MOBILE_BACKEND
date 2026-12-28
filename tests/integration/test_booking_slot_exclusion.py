"""The slot guarantee that only real Postgres can prove.

`ix_bookings_no_overlap` is a GiST exclusion constraint. SQLite has no such
thing, so the unit suite cannot see it at all -- it would accept both writes
and report a green run while the calendar double-books.

What the constraint is for: two customers may both *ask* for Saturday at ten,
and the provider chooses between them. Once one is real, the other must not
become real too. The constraint is scoped to the statuses that actually hold a
slot, which is why a request can sit alongside a confirmed booking but cannot
be accepted into one.

These tests cover the write that was missed. The insert path has always
translated the collision; the transition path -- a provider accepting the
second request -- committed without catching it, so a situation the system
understands perfectly well surfaced as "Something went wrong on our end".
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.exc import IntegrityError

from tests.conftest import requires_db

pytestmark = requires_db

SLOT_START = datetime(2027, 3, 6, 10, 0, tzinfo=UTC)
SLOT_END = SLOT_START + timedelta(hours=2)


@pytest.fixture
def slot_service(db, make_user):
    """A store and one bookable service to hang bookings off."""
    from app.models import Store
    from app.models.service import Service

    owner = make_user(role="vendor")
    suffix = uuid.uuid4().hex[:10]
    store = Store(
        id=f"store_{suffix}",
        slug=f"slot-store-{suffix}",
        title="Slot Test Services",
        image_key="stores/slot-test.jpg",
        vendor_user_id=owner.id,
    )
    db.add(store)
    db.flush()

    service = Service(
        id=f"svc_{suffix}",
        slug=f"slot-service-{suffix}",
        store_id=store.id,
        vendor_user_id=owner.id,
        title="Deep clean",
    )
    db.add(service)
    db.flush()
    return service


def _booking(service, customer, status: str, *, start=SLOT_START, end=SLOT_END):
    from app.models.service import Booking

    return Booking(
        booking_number=f"BKG-{uuid.uuid4().hex[:10].upper()}",
        service_id=service.id,
        store_id=service.store_id,
        provider_user_id=service.vendor_user_id,
        customer_user_id=customer.id,
        booking_type="scheduled",
        status=status,
        scheduled_start_at=start,
        scheduled_end_at=end,
    )


def test_two_confirmed_bookings_cannot_hold_the_same_slot(db, slot_service, make_user):
    """The failure this prevents: a provider is sent to two jobs at once and
    one customer is stood up. The application checks availability before
    writing, but that is a read-then-write -- under two concurrent requests
    both callers pass the check. The constraint is what makes it impossible."""
    db.add(_booking(slot_service, make_user(), "confirmed"))
    db.flush()

    db.add(_booking(slot_service, make_user(), "confirmed"))
    with pytest.raises(IntegrityError) as caught:
        db.flush()

    assert "ix_bookings_no_overlap" in str(caught.value.orig)


def test_unaccepted_requests_may_share_a_slot(db, slot_service, make_user):
    """Deliberately permitted, and the reason the constraint is scoped by
    status: several customers asking for the same time is the normal state of
    an inbox, not a conflict. Only acceptance reserves anything."""
    db.add(_booking(slot_service, make_user(), "pending_provider"))
    db.flush()

    db.add(_booking(slot_service, make_user(), "pending_provider"))
    db.flush()  # no raise: a request holds nothing


def test_declining_a_booking_frees_the_slot(db, slot_service, make_user):
    """Why status scoping beats bookkeeping: releasing a slot needs no cleanup
    pass, because a declined row stops matching the constraint entirely."""
    taken = _booking(slot_service, make_user(), "confirmed")
    db.add(taken)
    db.flush()

    taken.status = "declined"
    db.flush()

    db.add(_booking(slot_service, make_user(), "confirmed"))
    db.flush()  # the time is genuinely available again


def test_accepting_a_request_for_a_taken_slot_collides(db, slot_service, make_user):
    """The exact shape of the bug this file was written for.

    Nothing is inserted here -- a row that was legal as a pending request becomes
    illegal as a confirmation. `transition_booking` has to translate this
    collision just as the insert path does, or the provider is shown a 500 for
    a slot that was simply taken while they deliberated.
    """
    db.add(_booking(slot_service, make_user(), "confirmed"))
    db.flush()

    pending = _booking(slot_service, make_user(), "pending_provider")
    db.add(pending)
    db.flush()  # fine, it holds nothing yet

    pending.status = "confirmed"
    with pytest.raises(IntegrityError) as caught:
        db.flush()

    assert "ix_bookings_no_overlap" in str(caught.value.orig)


def test_the_collision_is_recognised_as_a_lost_slot(db, slot_service, make_user):
    """The translation itself: a bare IntegrityError is a 500, a recognised one
    is a 409 that names the problem. Pinned to the real database error rather
    than a hand-built exception, so a renamed constraint fails here."""
    from app.services.service_booking_service import _is_slot_collision

    db.add(_booking(slot_service, make_user(), "confirmed"))
    db.flush()
    db.add(_booking(slot_service, make_user(), "confirmed"))

    with pytest.raises(IntegrityError) as caught:
        db.flush()

    assert _is_slot_collision(caught.value)


def test_adjacent_bookings_are_not_overlapping(db, slot_service, make_user):
    """Back-to-back work is the common case and must not be rejected. The range
    is half-open -- `[)` -- so a job ending at noon and one starting at noon
    share an instant, not an interval."""
    db.add(_booking(slot_service, make_user(), "confirmed"))
    db.flush()

    db.add(
        _booking(
            slot_service,
            make_user(),
            "confirmed",
            start=SLOT_END,
            end=SLOT_END + timedelta(hours=1),
        )
    )
    db.flush()  # no raise: touching, not overlapping


def test_the_slot_is_held_per_service(db, slot_service, make_user):
    """Scoped by `service_id WITH =`: two different services may both be booked
    at ten. A marketplace-wide time lock would be wrong."""
    from app.models.service import Service

    db.add(_booking(slot_service, make_user(), "confirmed"))
    db.flush()

    suffix = uuid.uuid4().hex[:10]
    other = Service(
        id=f"svc_{suffix}",
        slug=f"slot-service-{suffix}",
        store_id=slot_service.store_id,
        vendor_user_id=slot_service.vendor_user_id,
        title="Window cleaning",
    )
    db.add(other)
    db.flush()

    db.add(_booking(other, make_user(), "confirmed"))
    db.flush()  # a different service, the same hour
