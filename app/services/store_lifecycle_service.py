"""Closing a shop, and the narrow window for undoing it.

Suspension says "not while we look into this". Deletion says the shop is gone.
Both take its products off every shopper surface through the same clause in
customer_visible_product_filters — a deleted shop is simply not sellable.

The row is never removed. Orders, payouts, reviews and receipts point at it, and
a shopper reading last month's receipt should still see who they bought from.
What changes is that it is marked closed everywhere it still appears.

Deletion is final for the vendor: they cannot undo it. An admin can, for
store_deletion_grace_days, because a shop deleted in frustration on a Tuesday is
often wanted back on Thursday and re-registering loses its history for good.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Store, User
from app.services.order_timeline_service import record_order_status_event  # noqa: F401

STORE_ACTIVE = "active"
STORE_SUSPENDED = "suspended"
STORE_DELETED = "deleted"


@dataclass(frozen=True)
class LifecycleRefusal(Exception):
    """Why a lifecycle change was not allowed."""

    reason: str

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.reason


def is_deleted(store: Store) -> bool:
    return store.status == STORE_DELETED


def restore_deadline(store: Store) -> datetime | None:
    """The moment an admin can no longer bring this shop back."""
    if not store.deleted_at:
        return None
    deleted_at = store.deleted_at
    if deleted_at.tzinfo is None:
        deleted_at = deleted_at.replace(tzinfo=UTC)
    return deleted_at + timedelta(days=settings.store_deletion_grace_days)


def can_restore(store: Store, *, now: datetime | None = None) -> bool:
    deadline = restore_deadline(store)
    if deadline is None:
        return False
    return (now or datetime.now(UTC)) < deadline


def delete_store(db: Session, store: Store, *, actor: User) -> Store:
    """Close a shop. Its products leave every shopper surface with it.

    Nothing is removed from the database. The products keep their rows because
    order items reference them, and they stop being sellable because their shop
    is no longer sellable — one rule, not a second flag per product that could
    drift out of step with the first.
    """
    if is_deleted(store):
        raise LifecycleRefusal("That shop is already deleted.")

    store.status = STORE_DELETED
    store.deleted_at = datetime.now(UTC)
    db.flush()
    return store


def restore_store(db: Session, store: Store, *, actor: User) -> Store:
    """Undo a deletion, while the grace period lasts."""
    if not is_deleted(store):
        raise LifecycleRefusal("That shop is not deleted.")
    if not can_restore(store):
        raise LifecycleRefusal(
            f"This shop was deleted more than {settings.store_deletion_grace_days} days "
            "ago and can no longer be restored."
        )

    # Back to suspended rather than active: a shop returning from deletion should
    # be looked at before it starts selling again, and lifting a suspension is a
    # deliberate second step.
    store.status = STORE_SUSPENDED
    store.deleted_at = None
    db.flush()
    return store
