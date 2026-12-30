"""The assistant's own answers, given when no AI service replies, must describe the app as it is."""

import pytest

from app.schemas.assistant import AssistantChatRequest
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
