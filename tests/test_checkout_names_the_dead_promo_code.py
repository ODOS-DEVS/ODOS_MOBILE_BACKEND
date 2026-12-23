"""A promo code that stopped being valid is named, not reported as bad totals.

The totals check recomputes everything server-side and refuses when the payload
disagrees. That is right, and unchanged. What was wrong was what it said.

The common way a shopper reaches it is not a broken client: they apply a code,
somebody else takes its last use, and by the time they press Pay the discount
the server computes is 0. They were told

    "The order totals didn't match the selected items."

which describes a bug in the app, names nothing they can act on, and is
actively misleading -- the items were fine. Reproduced on a running stack with
a single-use voucher already redeemed by another shopper.

The narrowness is the point: a wrong subtotal alongside a wrong discount is a
different problem and must not be explained away as a promo code.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from fastapi import HTTPException

from app.controllers.order_controller import _validate_order_totals


@dataclass
class _Payload:
    subtotal_amount: float
    discount_amount: float
    total_amount: float
    voucher_code: str | None = None


def _call(payload: _Payload, *, subtotal=25.0, discount=0.0, shipping=19.0):
    return _validate_order_totals(
        payload,
        computed_subtotal=subtotal,
        computed_discount=discount,
        validated_shipping=shipping,
    )


def test_a_correct_order_passes():
    assert _call(_Payload(25.0, 0.0, 44.0)) == 44.0


def test_a_dead_promo_code_is_named():
    with pytest.raises(HTTPException) as exc:
        _call(_Payload(25.0, 12.5, 31.5, voucher_code="QACONC"))
    assert "QACONC" in exc.value.detail
    assert "no longer valid" in exc.value.detail
    assert "didn't match" not in exc.value.detail


def test_a_wrong_subtotal_still_gets_the_plain_refusal():
    """Not every mismatch is a promo code, and saying so would hide tampering."""
    with pytest.raises(HTTPException) as exc:
        _call(_Payload(5.0, 12.5, 11.5, voucher_code="QACONC"))
    assert exc.value.detail == "The order totals didn't match the selected items."


def test_a_discount_mismatch_without_a_code_is_not_blamed_on_one():
    with pytest.raises(HTTPException) as exc:
        _call(_Payload(25.0, 12.5, 31.5, voucher_code=None))
    assert exc.value.detail == "The order totals didn't match the selected items."


def test_the_refusal_still_happens_in_every_case():
    """The message changed; the security property did not."""
    for payload in (
        _Payload(25.0, 12.5, 31.5, voucher_code="QACONC"),
        _Payload(5.0, 0.0, 24.0),
        _Payload(25.0, 0.0, 1.0),
    ):
        with pytest.raises(HTTPException) as exc:
            _call(payload)
        assert exc.value.status_code == 400


def test_a_claimed_discount_can_never_lower_the_charge_on_its_own():
    """The server's own figure is what is charged; the payload only has to agree."""
    assert _call(_Payload(25.0, 2.5, 41.5), discount=2.5) == 41.5
    with pytest.raises(HTTPException):
        _call(_Payload(25.0, 20.0, 24.0), discount=2.5)
