"""One person, two apps; a closed account; and the check an outside monitor reads."""

from __future__ import annotations

from sqlalchemy import select

from app.controllers.notification_controller import register_expo_push_token, unregister_expo_push_token
from app.models import Order
from app.models.assistant import AssistantConversation
from app.services import push_service
from app.services.account_deletion_service import delete_account
from tests.conftest import requires_db
from tests.test_trips import client_as  # noqa: F401  (fixture)

pytestmark = requires_db

SHOP, RIDER = "ExponentPushToken[shop]", "ExponentPushToken[rider]"


def test_each_app_rings_for_its_own_work(db, make_user):
    user = make_user()
    register_expo_push_token(db, user, SHOP, session_key="s")
    register_expo_push_token(db, user, RIDER, session_key="r", app="rider")
    assert (user.expo_push_token, user.rider_phone) == (SHOP, RIDER)

    unregister_expo_push_token(db, user, session_key="r")
    assert (user.expo_push_token, user.rider_push_token) == (SHOP, None)


def test_the_rider_app_alone_gets_everything(db, make_user):
    user = make_user()
    register_expo_push_token(db, user, RIDER, session_key="r", app="rider")
    assert (user.expo_push_token, user.rider_phone) == (RIDER, RIDER)
    unregister_expo_push_token(db, user, session_key="r")
    assert (user.expo_push_token, user.rider_phone) == (None, None)


def test_signing_out_of_the_shop_keeps_the_rider_app(db, make_user):
    user = make_user()
    register_expo_push_token(db, user, SHOP, session_key="s")
    register_expo_push_token(db, user, RIDER, session_key="r", app="rider")
    unregister_expo_push_token(db, user, session_key="s")
    assert user.rider_phone == RIDER


def test_a_phone_that_removed_the_app_is_forgotten(monkeypatch):
    class Answer:
        status_code, text = 200, ""

        def json(self):
            return {"data": {"status": "error", "details": {"error": "DeviceNotRegistered"}}}

    forgotten = []
    monkeypatch.setattr(push_service, "_ask_expo", lambda _payload: Answer())
    monkeypatch.setattr(push_service, "_forget_token", forgotten.append)
    push_service._post_to_expo({"to": SHOP}, user_id="x")
    assert forgotten == [SHOP]


def test_a_deleted_account_leaves_no_address_on_its_orders(db, make_user, make_order):
    user = make_user()
    order = make_order(user=user)
    order.status, order.address_landmark = "delivered", "Blue kiosk"
    db.add(AssistantConversation(user_id=user.id))
    db.flush()

    delete_account(db, user)
    db.refresh(order)

    assert (order.address_full_name, order.address_phone, order.address_street) == ("Deleted user", "", "")
    assert order.address_landmark is None
    assert order.address_city == "Accra"
    assert db.scalar(select(AssistantConversation).where(AssistantConversation.user_id == user.id)) is None
    assert db.get(Order, order.id).total_amount == 100.0


def test_the_ready_check_answers(client_as, make_user):  # noqa: F811
    answer = client_as(make_user()).get("/api/health/ready")
    assert (answer.status_code, answer.json()) == (200, {"status": "ready"})
