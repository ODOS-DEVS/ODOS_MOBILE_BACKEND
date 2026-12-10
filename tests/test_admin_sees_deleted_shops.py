"""An admin can find the shops they are allowed to bring back.

Deleting a shop is reversible for a grace period and there is a restore
endpoint, but `AdminStoreRead` carried none of it -- no `deleted_at`, no
deadline. The endpoint existed while nothing could tell you which shops it
applied to, or how long was left.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.core.config import settings
from app.schemas.admin import AdminStoreRead
from app.services.store_lifecycle_service import can_restore, restore_deadline


def _store(deleted_at=None):
    return SimpleNamespace(deleted_at=deleted_at)


def test_the_admin_payload_carries_the_deletion_and_its_deadline():
    for field in ("deleted_at", "restore_deadline", "can_restore"):
        assert field in AdminStoreRead.model_fields, field


def test_an_open_shop_has_no_deadline_and_cannot_be_restored():
    store = _store()
    assert restore_deadline(store) is None
    assert can_restore(store) is False


def test_a_freshly_deleted_shop_can_be_restored():
    store = _store(datetime.now(UTC))
    assert can_restore(store) is True
    assert restore_deadline(store) is not None


def test_the_deadline_is_the_configured_grace_period():
    deleted = datetime.now(UTC)
    deadline = restore_deadline(_store(deleted))
    assert deadline == deleted + timedelta(days=settings.store_deletion_grace_days)


def test_a_shop_past_the_window_reports_that_it_cannot_come_back():
    """The button has to disappear rather than fail when pressed."""
    stale = datetime.now(UTC) - timedelta(days=settings.store_deletion_grace_days + 1)
    assert can_restore(_store(stale)) is False


def test_a_naive_timestamp_does_not_crash_the_comparison():
    """Postgres can hand back a naive datetime; comparing it to an aware `now`
    raises, and this is read on every admin store row."""
    naive = datetime.now(UTC).replace(tzinfo=None)
    assert can_restore(_store(naive)) is True
