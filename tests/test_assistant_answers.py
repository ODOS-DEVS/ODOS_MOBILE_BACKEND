"""The assistant's own answers, given when no AI service replies, must describe the app as it is."""

from datetime import UTC, datetime

import pytest

from app.models import AssistantConversation, AssistantMessage, User
from app.schemas.assistant import AssistantChatRequest
from app.services.assistant_context import AssistantUserSnapshot
from app.services.assistant_memory import history_from_conversation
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


def test_returning_an_order_is_about_the_return():
    answer = _fallback_reply(AssistantChatRequest(message="I want to return my order"), None)
    assert answer.suggested_actions[0].route.endswith("/Returns")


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


@pytest.mark.parametrize(
    ("question", "is_booking"),
    [
        ("Can I book a plumber?", True), ("Book a cleaner", True), ("Where are my bookings?", True),
        ("a book about cooking", False), ("I want a cooking book", False), ("Do you sell books?", False),
        ("Can I buy a book on Ghana?", False), ("Looking for my book about yam", False),
    ],
)
def test_a_book_to_read_is_not_a_booking(question, is_booking):
    actions = _fallback_reply(AssistantChatRequest(message=question), None).suggested_actions
    assert ("/screens/services" in [action.route for action in actions[:1]]) is is_booking


def test_a_reopened_chat_keeps_each_question_above_its_answer(db, make_user):
    chat = AssistantConversation(user_id=make_user().id)
    db.add(chat)
    db.flush()
    for turn in range(2):
        asked = datetime(2026, 12, 30, 12, turn, tzinfo=UTC)
        for role in ("assistant", "user"):
            db.add(
                AssistantMessage(conversation_id=chat.id, role=role, content=f"{role} {turn}", created_at=asked)
            )
    db.flush()
    order = ["user 0", "assistant 0", "user 1", "assistant 1"]
    assert [row["content"] for row in history_from_conversation(db, chat.id)] == order
