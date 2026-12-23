"""A shop that cannot fulfil must not be able to take the money.

Checkout validated the product and never the shop behind it. A suspended or
closed store's items left the catalogue immediately, but anything already in a
cart -- or on a page opened a minute before the suspension -- still went
through and was charged. The shopper paid a shop in no position to deliver,
and getting that money back is a refund, a notification and somebody's
afternoon.

The product checks were all present and correct. That is what made this easy to
miss: the function looked thorough.
"""

from __future__ import annotations

import inspect

from app.controllers.order_controller import _validate_checkout_items
from app.services.inventory_service import SELLABLE_STORE_STATUSES


def test_checkout_checks_the_shop_and_not_only_the_product():
    source = inspect.getsource(_validate_checkout_items)
    assert "SELLABLE_STORE_STATUSES" in source, (
        "checkout must decide sellability from the same set the catalogue uses"
    )
    assert "deleted_at" in source, "a closed shop is not a sellable shop"


def test_it_reuses_the_catalogues_definition_rather_than_restating_it():
    """Two definitions of 'this shop can sell' is one more than can stay true."""
    source = inspect.getsource(_validate_checkout_items)
    assert '"active"' not in source.split("sellable_store_ids")[-1][:400], (
        "status is compared against the shared tuple, not a literal"
    )


def test_only_active_counts_as_sellable():
    assert SELLABLE_STORE_STATUSES == ("active",)


def test_a_shopper_is_not_told_whose_shop_was_suspended():
    """Same wording as any unavailable item. Which shop was suspended and why
    is not a shopper's business, and the outcome for them is identical.

    Checks the messages that actually reach someone, not the source around
    them -- the comments explaining the guard naturally say "suspended", and a
    test that reads those is testing the wrong text.
    """
    import re

    source = inspect.getsource(_validate_checkout_items)
    messages = re.findall(r'detail=f?"([^"]+)"', source)

    assert messages.count("{product.title or item.title} is no longer available.") == 2, (
        "a closed shop and an inactive product read the same to a shopper"
    )
    for message in messages:
        for leak in ("suspend", "closed", "deleted", "banned"):
            assert leak not in message.lower(), f"{message!r} leaks {leak}"
