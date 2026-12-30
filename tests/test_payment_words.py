"""Someone whose payment failed reads a sentence, not the provider's status word."""

import pytest

from app.controllers.payment_controller import _unsuccessful_payment_message
from app.services.kutanapay_service import FAILED_STATUSES, PENDING_STATUSES


@pytest.mark.parametrize("word", sorted(FAILED_STATUSES | PENDING_STATUSES | {"abandoned"}))
def test_a_bare_status_word_becomes_a_sentence(word: str) -> None:
    status = "pending" if word in PENDING_STATUSES else "failed"
    for said in (word, word.upper(), f"{word}."):
        message = _unsuccessful_payment_message(payment_status=status, gateway_response=said)
        assert message.rstrip(".").lower() != word
        assert len(message.split()) > 4


def test_a_real_explanation_is_passed_on() -> None:
    message = _unsuccessful_payment_message(
        payment_status="failed", gateway_response="Insufficient funds"
    )
    assert message == "Insufficient funds."


@pytest.mark.parametrize("status", ["failed", "cancelled", "pending"])
def test_silence_still_gets_an_answer(status: str) -> None:
    assert _unsuccessful_payment_message(payment_status=status, gateway_response=None)
