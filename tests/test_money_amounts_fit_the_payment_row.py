"""No price may exceed what the payment row can store.

`payment_transactions.amount_subunit` is a Postgres `integer`, so it holds at most 2^31-1
subunits — GHS 21,474,836.47. Nothing checked that, on either side of the marketplace:

    a quotation sent for 99,999,999  -> accepted, became a booking for that amount, and
                                        checkout died in db.commit() with
                                        NumericValueOutOfRange, returning 500
    a product priced 99,999,999      -> created (201); an order containing it would overflow
                                        the identical column

The failure landed on the CUSTOMER, at the moment they tried to pay, for a number the VENDOR
typed. Refusing it at entry puts the error where the mistake was made.

The ceiling is derived from the column rather than chosen, so it is a fact about storage and
not a judgement about how large a job may be.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.schemas.service import QuotationOfferWrite, QuotationSendWrite
from app.services.finance_math import MAX_AMOUNT, MAX_SUBUNIT, amount_to_subunit


def test_the_ceiling_matches_a_postgres_integer():
    assert MAX_SUBUNIT == 2**31 - 1
    assert pytest.approx(21_474_836.47) == MAX_AMOUNT


def test_the_largest_allowed_amount_still_fits_the_column():
    """The boundary has to survive the float -> subunit conversion, not just the comparison."""
    assert amount_to_subunit(MAX_AMOUNT) <= MAX_SUBUNIT


@pytest.mark.parametrize("model", [QuotationSendWrite, QuotationOfferWrite])
def test_a_typo_sized_amount_is_refused(model):
    with pytest.raises(ValidationError):
        model(amount=99_999_999)


@pytest.mark.parametrize("model", [QuotationSendWrite, QuotationOfferWrite])
def test_one_pesewa_over_the_ceiling_is_refused(model):
    with pytest.raises(ValidationError):
        model(amount=MAX_AMOUNT + 0.01)


@pytest.mark.parametrize("model", [QuotationSendWrite, QuotationOfferWrite])
def test_exactly_the_ceiling_is_allowed(model):
    assert model(amount=MAX_AMOUNT).amount == MAX_AMOUNT


@pytest.mark.parametrize("model", [QuotationSendWrite, QuotationOfferWrite])
def test_ordinary_amounts_are_untouched(model):
    assert model(amount=280).amount == 280


def test_a_counter_offer_still_may_not_be_zero_while_a_quote_may():
    """The two fields differ deliberately and the cap must not have flattened that.

    A provider may quote 0 (a free call-out); an offer in a negotiation may not be 0, which
    would be an empty position rather than a price.
    """
    assert QuotationSendWrite(amount=0).amount == 0
    with pytest.raises(ValidationError):
        QuotationOfferWrite(amount=0)
