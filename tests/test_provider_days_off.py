"""A provider can see the days they closed and open them again."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from test_provider_projects import _service, _store

from app.controllers.service_controller import (
    add_availability_exception,
    list_availability_exceptions,
    remove_availability_exception,
)
from app.schemas.service import AvailabilityExceptionWrite


@pytest.fixture
def provider(db, make_user):
    vendor = make_user(role="vendor")
    store = _store(db, vendor)
    return vendor, _service(db, store, "Tiling"), _service(db, store, "Grouting")


def _close(db, vendor, days, service=None):
    day = datetime.now(UTC).date() + timedelta(days=days)
    payload = AvailabilityExceptionWrite(exception_date=day, service_id=service and service.id)
    return add_availability_exception(db, payload, vendor)


def test_lists_what_is_ahead_for_this_service(db, provider):
    vendor, tiling, grouting = provider
    later = _close(db, vendor, 9, tiling)
    whole_store = _close(db, vendor, 3)
    today = _close(db, vendor, 0, tiling)
    _close(db, vendor, -1, tiling)
    _close(db, vendor, 4, grouting)
    listed = [row.id for row in list_availability_exceptions(db, tiling.id, vendor)]
    assert listed == [today.id, whole_store.id, later.id]


def test_a_closed_day_can_be_opened_again(db, provider):
    vendor, tiling, _ = provider
    row = _close(db, vendor, 2, tiling)
    remove_availability_exception(db, row.id, vendor)
    assert list_availability_exceptions(db, tiling.id, vendor) == []


def test_nobody_else_can_see_or_open_it(db, provider, make_user):
    vendor, tiling, _ = provider
    row = _close(db, vendor, 2, tiling)
    stranger = make_user(role="vendor")
    _store(db, stranger, title="Another")
    for attempt in (
        lambda: remove_availability_exception(db, row.id, stranger),
        lambda: list_availability_exceptions(db, tiling.id, stranger),
    ):
        with pytest.raises(HTTPException) as refused:
            attempt()
        assert refused.value.status_code in (403, 404)
