"""The assistant's own answers, given when no AI service replies, must describe the app as it is."""

import pytest

from app.models import User
from app.schemas.assistant import AssistantChatRequest
from app.services.assistant_context import AssistantUserSnapshot
from app.services.assistant_service import _fallback_reply

QUESTIONS = (
    "Where is my order?",
    "How do I use a voucher at checkout?",
    "How do I start a return?",
    "I want to talk to a human",
    "Hello",
)


@pytest.mark.parametrize("question", QUESTIONS)
def test_an_answer_names_only_what_the_app_has(question):
    reply = _fallback_reply(AssistantChatRequest(message=question), None).reply
    for gone in ("Browse Wallet", "Profile >", "store"):
        assert gone not in reply


def test_voucher_help_points_at_the_promo_code_box():
    reply = _fallback_reply(AssistantChatRequest(message="use my voucher"), None).reply
    assert "Add a promo code" in reply


def test_message_the_shop_opens_the_shop_and_not_its_owner():
    snapshot = AssistantUserSnapshot()
    snapshot.latest_order_id, snapshot.latest_order_number, snapshot.latest_store_id = "o1", "ODOS-1", "store-1"
    answer = _fallback_reply(AssistantChatRequest(message="Where is my order?"), User(full_name="Ama"), snapshot)
    chat = next(action for action in answer.suggested_actions if "chat" in action.route)
    assert chat.params == {"vendorId": "store-1"}


def test_booking_has_an_answer_and_a_signed_in_person_is_not_told_to_log_in():
    booking = _fallback_reply(AssistantChatRequest(message="How do I book a service?"), None)
    assert booking.suggested_actions[0].route == "/screens/services"
    assert "Log in" not in _fallback_reply(AssistantChatRequest(message="Hello"), User(full_name="Ama")).reply
