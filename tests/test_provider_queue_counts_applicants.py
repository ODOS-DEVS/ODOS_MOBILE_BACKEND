"""The provider queue holds people who applied, and its count is its length."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.controllers.admin.services import awaiting_provider_decision, list_provider_applications
from app.core.database import engine
from app.models import Store


@pytest.fixture
def db():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", autoflush=False)
    try:
        yield session
    finally:
        session.close()
        outer.rollback()
        connection.close()


def _shop(db, applied_at):
    key = f"st_{uuid.uuid4().hex[:12]}"
    store = Store(
        id=key, slug=key, title="Shop", image_key="stores/x.jpg", offerings=["services"],
        provider_verification="pending", provider_applied_at=applied_at,
    )
    db.add(store)
    db.flush()
    return store


def test_only_a_shop_that_applied_is_waiting(db):
    applied, never_applied = _shop(db, datetime.now(UTC)), _shop(db, None)
    waiting = {store.id for store in list_provider_applications(db)}
    assert applied.id in waiting
    assert never_applied.id not in waiting
    assert db.scalar(select(func.count(Store.id)).where(*awaiting_provider_decision())) == len(waiting)
