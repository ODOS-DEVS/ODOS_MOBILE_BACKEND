"""A person working alone is never booked for two of their services at once; a team can be."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from tests.conftest import requires_db
from tests.integration.test_booking_slot_exclusion import SLOT_START, _booking, slot_service  # noqa: F401

pytestmark = requires_db


@pytest.fixture
def two_services(db, slot_service):  # noqa: F811
    from app.models.service import Service, ServiceAvailabilityRule

    other = Service(
        id=f"svc_{uuid.uuid4().hex[:10]}", slug=f"other-{uuid.uuid4().hex[:8]}", store_id=slot_service.store_id,
        vendor_user_id=slot_service.vendor_user_id, title="Carpet wash", status="active",
        lead_time_hours=0, max_advance_days=365,
    )
    db.add(other)
    db.flush()
    db.add(
        ServiceAvailabilityRule(
            service_id=other.id, weekday=SLOT_START.weekday(),
            start_time=SLOT_START.time(), end_time=(SLOT_START + timedelta(hours=4)).time(),
        )
    )
    db.flush()
    return slot_service, other


def _works_alone(db, service, alone):
    from app.models import Store

    db.get(Store, service.store_id).works_alone = alone
    db.flush()


def _offered(db, service):
    from app.services.service_availability import available_slots

    return [
        slot.start_at.hour
        for slot in available_slots(
            db, service, day=SLOT_START.date(), duration_minutes=60, now=SLOT_START - timedelta(days=2)
        )
        if slot.start_at.minute == 0
    ]


def test_times_taken_by_another_service(db, two_services, make_user):
    first, other = two_services
    db.add(_booking(first, make_user(), "confirmed"))
    db.flush()
    assert _offered(db, other) == [10, 11, 12, 13]
    _works_alone(db, first, True)
    assert _offered(db, other) == [12, 13]


def test_accepting_two_jobs_for_one_time(db, two_services, make_user):
    from app.services.service_booking_service import SlotTakenError, record_status_change

    first, other = two_services
    db.add(_booking(first, make_user(), "confirmed"))
    asked, later = _booking(other, make_user(), "pending_provider"), _booking(
        other, make_user(), "pending_provider", start=SLOT_START + timedelta(hours=2), end=SLOT_START + timedelta(hours=3)
    )
    db.add_all([asked, later])
    _works_alone(db, first, True)
    with pytest.raises(SlotTakenError):
        record_status_change(db, asked, to_status="pending_payment", actor_role="provider")
    assert asked.status == "pending_provider"
    record_status_change(db, later, to_status="pending_payment", actor_role="provider")

    _works_alone(db, first, False)
    record_status_change(db, asked, to_status="pending_payment", actor_role="provider")
    db.flush()
