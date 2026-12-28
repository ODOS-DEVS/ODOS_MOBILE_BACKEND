"""Prices in cedis with pesewas (decision D9, UX-013).

Product and promotion prices used to be whole-cedi integers, so a vendor
pricing an item at GH₵150.50 could not: the web form stripped the "." and
saved 15050, and the API would have refused 150.50 anyway. Prices are now
stored as NUMERIC(12, 2) and travel as JSON numbers.

* `PriceIn` -- what a client may send. Parsed with `Decimal` (never via a
  binary float), so "150.50", "150.5", 150.5 and 150 are all accepted;
  more than two decimal places, zero, negatives, non-numbers, NaN/Infinity and
  anything above the payment ceiling are refused with 422. Never rounded or
  rewritten silently.
* `PriceOut` -- what the API returns. A whole amount is serialised as an
  integer (150, as before), anything with pesewas as a number with at most two
  decimals (150.5). Clients that assumed integers keep working for every
  existing price.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Annotated

from pydantic import BeforeValidator, PlainSerializer

from app.services.finance_math import MAX_AMOUNT

_CENT = Decimal("0.01")


def parse_price(value: object) -> float | None:
    """A validated price as a float with at most 2 dp, or None for blank."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Enter a price in cedis, for example 150 or 150.50.")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
    elif isinstance(value, float):
        # repr gives the shortest decimal that round-trips: 150.5 -> "150.5".
        text = repr(value)
    elif isinstance(value, (int, Decimal)):
        text = str(value)
    else:
        raise ValueError("Enter a price in cedis, for example 150 or 150.50.")
    try:
        amount = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("Enter a price in cedis, for example 150 or 150.50.") from exc
    if not amount.is_finite():
        raise ValueError("Enter a price in cedis, for example 150 or 150.50.")
    if amount <= 0:
        raise ValueError("The price must be more than GH₵0.")
    if amount > Decimal(str(MAX_AMOUNT)):
        raise ValueError(f"The price can be at most GH₵{MAX_AMOUNT:,.2f}.")
    if amount != amount.quantize(_CENT):
        raise ValueError("Prices can have at most two decimal places (pesewas).")
    return float(amount.quantize(_CENT))


def compact_price(value: float | int | Decimal | None) -> float | int | None:
    """150.0 -> 150, 150.5 -> 150.5, rounded to pesewas."""
    if value is None:
        return None
    amount = Decimal(str(value)).quantize(_CENT)
    if amount == amount.to_integral_value():
        return int(amount)
    return float(amount)


PriceIn = Annotated[float, BeforeValidator(parse_price)]
#: Optional input: None or a blank string means "not given".
OptionalPriceIn = Annotated[float | None, BeforeValidator(parse_price)]
PriceOut = Annotated[float, PlainSerializer(compact_price, return_type=float | int | None)]
OptionalPriceOut = Annotated[float | None, PlainSerializer(compact_price, return_type=float | int | None)]
