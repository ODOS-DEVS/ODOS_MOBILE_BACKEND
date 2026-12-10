"""Deleting a shop, and the narrow window for undoing it.

Deletion is final for the vendor — they cannot restore it. An admin can, for
store_deletion_grace_days, because a shop deleted in frustration on a Tuesday is
often wanted back on Thursday and re-registering loses its reviews, ratings and
order history for good.

The row is never removed. Orders, payouts and receipts point at it, and a
shopper reading last month's receipt should still see who they bought from.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services.store_lifecycle_service import (
    STORE_DELETED,
    STORE_SUSPENDED,
    LifecycleRefusal,
    can_restore,
    delete_store,
    is_deleted,
    restore_deadline,
    restore_store,
)


class _Db:
    def flush(self):
        pass


def _store(status="active", deleted_at=None):
    return SimpleNamespace(id="store-1", status=status, deleted_at=deleted_at)


def _actor():
    return SimpleNamespace(id="admin-1")


class TestDeleting:
    def test_a_shop_is_marked_deleted_and_dated(self):
        store = _store()
        delete_store(_Db(), store, actor=_actor())

        assert store.status == STORE_DELETED
        assert store.deleted_at is not None
        assert is_deleted(store)

    def test_deleting_twice_is_refused(self):
        store = _store(status=STORE_DELETED, deleted_at=datetime.now(UTC))
        with pytest.raises(LifecycleRefusal):
            delete_store(_Db(), store, actor=_actor())

    def test_its_products_stop_selling_through_the_shared_clause(self):
        """No per-product flag is set. A second flag is a second thing that can
        disagree with the first."""
        from app.services.inventory_service import SELLABLE_STORE_STATUSES

        assert STORE_DELETED not in SELLABLE_STORE_STATUSES


class TestRestoring:
    def test_a_recently_deleted_shop_can_come_back(self):
        store = _store(status=STORE_DELETED, deleted_at=datetime.now(UTC) - timedelta(days=1))
        restore_store(_Db(), store, actor=_actor())

        # Suspended, not active: it should be looked at before it sells again.
        assert store.status == STORE_SUSPENDED
        assert store.deleted_at is None

    def test_past_the_grace_period_it_cannot(self):
        store = _store(
            status=STORE_DELETED,
            deleted_at=datetime.now(UTC) - timedelta(days=settings.store_deletion_grace_days + 1),
        )
        with pytest.raises(LifecycleRefusal) as refused:
            restore_store(_Db(), store, actor=_actor())
        assert "no longer be restored" in str(refused.value)

    def test_restoring_a_live_shop_is_refused(self):
        with pytest.raises(LifecycleRefusal):
            restore_store(_Db(), _store(status="active"), actor=_actor())

    def test_the_deadline_is_the_configured_window(self):
        deleted_at = datetime.now(UTC)
        store = _store(status=STORE_DELETED, deleted_at=deleted_at)
        expected = deleted_at + timedelta(days=settings.store_deletion_grace_days)
        assert restore_deadline(store) == expected

    def test_a_naive_timestamp_does_not_break_the_clock(self):
        """Postgres can hand back a naive datetime; comparing it would raise."""
        store = _store(status=STORE_DELETED, deleted_at=datetime.now(UTC).replace(tzinfo=None))
        assert can_restore(store) is True

    def test_a_live_shop_has_no_deadline(self):
        assert restore_deadline(_store()) is None
