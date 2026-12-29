"""A chat alert or a delivery code goes to the person it was sent to and nobody else."""

import uuid

import pytest
from sqlalchemy.orm import Session

from app.controllers.admin.commerce import list_admin_notifications
from app.controllers.notification_controller import create_notification_event, list_notification_events
from app.core.database import engine
from app.models import User
from app.services.notification_audience import PRIVATE_KINDS, SHOPPER, VENDOR, audience_for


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


def _person(db, **extra):
    user = User(full_name="Test", email=f"{uuid.uuid4().hex}@test.example", hashed_password="x", **extra)
    db.add(user)
    db.flush()
    return user


def _tell(db, user, kind):
    return create_notification_event(db, user, kind=kind, title="Reply", body="a private word", icon="chat")


@pytest.mark.parametrize("kind", sorted(PRIVATE_KINDS))
def test_the_admin_feed_never_shows_a_private_message(db, kind):
    admin, person = _person(db, role="admin", admin_permission="super_admin"), _person(db)
    private, ordinary = _tell(db, person, kind), _tell(db, person, "order_status_update")
    ids = {str(item.id) for item in list_admin_notifications(db, admin, limit=100).items}
    assert str(private.id) not in ids
    assert str(ordinary.id) in ids


@pytest.mark.parametrize("kind", ["customer_chat_message", "support_chat_message"])
def test_a_shopper_sees_that_somebody_replied(db, kind):
    shopper = _person(db)
    event = _tell(db, shopper, kind)
    assert audience_for(kind) == SHOPPER
    assert str(event.id) in {str(item.id) for item in list_notification_events(db, shopper)}


def test_a_message_to_a_shop_stays_shop_business():
    assert audience_for("vendor_chat_message") == VENDOR


def test_staff_are_told_apart_from_the_people_a_delivery_message_is_for(db):
    admin, shopper = _person(db, role="admin", admin_permission="super_admin"), _person(db)
    theirs, staff, order = (
        _tell(db, shopper, "delivery_rider_arrived"),
        _tell(db, admin, "delivery_unclaimed"),
        _tell(db, shopper, "order_status_update"),
    )
    marked = {str(item.id): item.for_someone_else for item in list_admin_notifications(db, admin, limit=100).items}
    assert (marked[str(theirs.id)], marked[str(staff.id)], marked[str(order.id)]) == (True, False, False)
