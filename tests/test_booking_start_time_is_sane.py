"""A booking's start time must be one someone could actually turn up at.

`assert_slot_bookable` enforces notice and horizon, but the booking path only called it when
the quote had a duration:

    if quote.duration_minutes > 0:
        ... assert_slot_bookable(...)

A fixed-price service with no appointment length skipped the whole block, so `start_at` was
stored unchecked. Reproduced against a running stack: a booking CREATED on 21 December was
accepted with a scheduled start of 16 December and persisted that way — work that could never
be attended, sitting in the provider's calendar.

The notice and horizon rules do not depend on windows, so they now live in
`assert_lead_time_respected` and both paths use it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from app.services.service_availability import (
    AvailabilityError,
    assert_lead_time_respected,
)

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


@dataclass
class _Service:
    lead_time_hours: int = 2
    max_advance_days: int = 60
    timezone: str = "UTC"


def _check(offset: timedelta, service: _Service | None = None) -> None:
    assert_lead_time_respected(service or _Service(), start_at=NOW + offset, now=NOW)


@pytest.mark.parametrize(
    "offset",
    [timedelta(days=-5), timedelta(hours=-1), timedelta(minutes=-1)],
    ids=["five-days-ago", "an-hour-ago", "a-minute-ago"],
)
def test_a_start_in_the_past_is_refused(offset):
    with pytest.raises(AvailabilityError):
        _check(offset)


def test_a_start_inside_the_notice_window_is_refused():
    with pytest.raises(AvailabilityError, match="2 hours' notice"):
        _check(timedelta(hours=1))


def test_a_start_that_respects_the_notice_is_accepted():
    _check(timedelta(hours=3))


def test_the_notice_boundary_itself_is_accepted():
    """Exactly the stated notice is enough; the message promises "at least"."""
    _check(timedelta(hours=2))


def test_a_start_beyond_the_horizon_is_refused():
    with pytest.raises(AvailabilityError, match="60 days ahead"):
        _check(timedelta(days=61))


def test_a_provider_taking_immediate_work_still_cannot_be_booked_in_the_past():
    """`lead_time_hours = 0` means "any time from now", not "any time at all".

    The message changes too: "at least 0 hours' notice" explains nothing.
    """
    immediate = _Service(lead_time_hours=0)
    _check(timedelta(minutes=1), immediate)
    with pytest.raises(AvailabilityError, match="time in the future"):
        _check(timedelta(minutes=-1), immediate)
