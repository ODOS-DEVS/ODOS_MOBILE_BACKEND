"""The shape of a provider's answer to an enquiry.

A provider could not send a quote at all: the website posted `quoted_amount`
and `provider_message` -- the names the *response* uses -- so the required
`amount` was missing and every send came back 422 "Field required".

That is a client bug, and the client is fixed. These pin the contract so the
next client to drift is caught here instead of on staging, and record what the
endpoint will and will not accept.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.service import QuotationSendWrite


class TestTheFieldNames:
    def test_the_request_uses_amount_and_message(self):
        payload = QuotationSendWrite(amount=1500.0, message="Two coats, paint included.")
        assert payload.amount == 1500.0
        assert payload.message == "Two coats, paint included."

    def test_the_response_field_names_are_not_accepted_as_a_price(self):
        """`quoted_amount` is what comes back, not what goes in. Sending it
        leaves `amount` missing, which is the 422 providers were hitting."""
        with pytest.raises(ValidationError):
            QuotationSendWrite.model_validate(
                {"quoted_amount": 1500.0, "provider_message": "Two coats."}
            )

    def test_a_price_is_required(self):
        with pytest.raises(ValidationError):
            QuotationSendWrite.model_validate({"message": "I'll do it."})

    def test_a_message_is_optional(self):
        assert QuotationSendWrite(amount=800.0).message is None


class TestTheDuration:
    def test_minutes_are_what_the_api_stores(self):
        """The form offers hours and days because a three-week fit-out is
        30,240 minutes and nobody types that. The conversion happens in the
        client; the contract stays minutes."""
        three_days = QuotationSendWrite(amount=5000.0, estimated_duration_minutes=60 * 24 * 3)
        assert three_days.estimated_duration_minutes == 4320

    def test_a_duration_is_optional(self):
        assert QuotationSendWrite(amount=800.0).estimated_duration_minutes is None

    def test_zero_is_refused(self):
        """A job of no length is not an estimate, it is an empty field that
        got sent anyway."""
        with pytest.raises(ValidationError):
            QuotationSendWrite(amount=800.0, estimated_duration_minutes=0)

    def test_a_negative_duration_is_refused(self):
        with pytest.raises(ValidationError):
            QuotationSendWrite(amount=800.0, estimated_duration_minutes=-60)


class TestThePrice:
    def test_a_negative_price_is_refused(self):
        with pytest.raises(ValidationError):
            QuotationSendWrite(amount=-1.0)

    def test_zero_is_refused(self):
        """D15 (BIZ-033): a GHS 0 quote became a booking that could never be
        paid or confirmed and held its slot for good. A provider waiving the
        fee is real, but no zero-value booking path exists to carry it, so
        the quote is refused rather than half-honoured."""
        with pytest.raises(ValidationError):
            QuotationSendWrite(amount=0.0)
