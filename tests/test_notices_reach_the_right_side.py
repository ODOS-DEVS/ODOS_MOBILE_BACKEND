"""A notice says whose side it is, and reaches that person's feed."""

from types import SimpleNamespace

import pytest

from app.controllers import negotiation_controller
from app.controllers.notification_controller import create_notification_event, list_notification_events
from app.models.user import VendorStatus
from app.services import service_notifications as told
from tests.conftest import requires_db

pytestmark = requires_db


def _feed(db, user) -> set[str]:
    return {item.kind for item in list_notification_events(db, user)}


def _tell(db, user, kind, route):
    create_notification_event(db, user, kind=kind, title="t", body="b", icon="i", route_type=route, route_target_id="1")
    db.commit()


def test_a_turned_down_applicant_can_read_why(db, make_user):
    applicant = make_user()
    applicant.vendor_status = VendorStatus.REJECTED
    _tell(db, applicant, "vendor_rejected", "profile")
    assert "vendor_rejected" in _feed(db, applicant)


def test_a_suspended_seller_does_not_see_money_landing(db, make_user):
    seller = make_user(role="vendor")
    seller.vendor_status = VendorStatus.SUSPENDED
    for kind, route in (("wallet_credit", "vendor_wallet"), ("order_cancelled", "order"), ("no_route", None)):
        _tell(db, seller, kind, route)
    assert _feed(db, seller) == {"order_cancelled", "no_route"}
    seller.vendor_status = VendorStatus.APPROVED
    assert "wallet_credit" in _feed(db, seller)


@pytest.fixture
def sent(monkeypatch):
    kinds: list[tuple] = []
    monkeypatch.setattr(told, "create_notification_event", lambda _db, user, *, kind, **_: kinds.append((user, kind)))
    monkeypatch.setattr(told, "send_expo_push_notification", lambda **_: None)
    monkeypatch.setattr(told, "_provider", lambda *_: "provider")
    monkeypatch.setattr(told, "_customer", lambda *_: "customer")
    return kinds


BOOKING = SimpleNamespace(id="b1", booking_number="BKG-1", status="confirmed", payment_deadline_at=None, booking_type="request")


@pytest.mark.parametrize(
    ("tell", "expected"),
    [
        (lambda: told.notify_booking_confirmed(None, BOOKING), {("customer", "booking_confirmed"), ("provider", "booking_confirmed_seller")}),
        (lambda: told.notify_free_booking(None, BOOKING), {("provider", "booking_confirmed_seller")}),
        (lambda: told.notify_booking_expired(None, BOOKING), {("customer", "booking_expired"), ("provider", "booking_expired_seller")}),
        (lambda: told.notify_booking_cancelled(None, BOOKING, by_role="customer"), {("provider", "booking_cancelled_seller")}),
        (lambda: told.notify_booking_cancelled(None, BOOKING, by_role="provider"), {("customer", "booking_cancelled")}),
        (
            lambda: told.notify_dispute_resolved(None, BOOKING, reference="D1", resolution="completed"),
            {("customer", "booking_dispute_resolved"), ("provider", "booking_dispute_resolved_seller")},
        ),
    ],
)
def test_a_provider_hears_of_a_booking_as_a_seller(sent, tell, expected):
    tell()
    assert set(sent) == expected


def test_each_side_of_a_price_offer_is_told_apart(db, make_user, monkeypatch):
    kinds = []
    monkeypatch.setattr(negotiation_controller, "create_notification_event", lambda _db, user, *, kind, **_: kinds.append((user.id, kind)))
    shopper, seller = make_user(), make_user(role="vendor")
    haggle = SimpleNamespace(id="n1", vendor_user_id=seller.id, customer_user_id=shopper.id)
    for person in (shopper, seller):
        negotiation_controller._notify(db, recipient_id=person.id, negotiation=haggle, kind="negotiation_agreed", title="t", body="b")
    assert kinds == [(shopper.id, "negotiation_agreed"), (seller.id, "negotiation_agreed_seller")]
