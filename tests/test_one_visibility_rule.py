"""Every surface that shows a product asks the same question.

The audit found products listed on the homepage and /deals whose own page
returned 404 -- they belonged to a vendor that was no longer active. The
catalog and the product page already shared a rule; the home feed and store
sections did not. Each had its own copy, written when the rule was three
conditions, and the shared one has since grown a fourth: whether the shop can
sell at all.

A copy of a rule is a rule that will fall behind. These tests fail if one does.
"""

from __future__ import annotations

import inspect

from app.services import home_feed_service, store_section_service
from app.services.inventory_service import (
    PLATFORM_STORE_SLUG,
    SELLABLE_STORE_STATUSES,
    customer_visible_product_filters,
)

SOURCES = (home_feed_service, store_section_service)


def test_no_surface_restates_the_rule_itself():
    for module in SOURCES:
        src = inspect.getsource(module)
        assert "customer_visible_product_filters" in src, (
            f"{module.__name__} must ask the shared filter, not restate it"
        )


def test_no_surface_hand_rolls_the_stock_and_status_pair():
    """The exact shape the copies had. Its return is how this regresses."""
    for module in SOURCES:
        src = inspect.getsource(module)
        assert 'Product.status == "active"' not in src, module.__name__
        assert "Product.stock > 0" not in src, module.__name__


def test_the_shared_filter_covers_the_shop_not_only_the_product():
    """What the copies were missing, and the whole point of sharing it."""
    src = inspect.getsource(customer_visible_product_filters)
    assert "Store" in src and "SELLABLE_STORE_STATUSES" in src


def test_only_active_shops_are_sellable():
    assert SELLABLE_STORE_STATUSES == ("active",)


def test_the_support_shop_is_named_once():
    assert PLATFORM_STORE_SLUG == "odos-official"


def test_order_lines_judge_availability_by_the_same_rule():
    """An order line calls a product gone exactly when its page would 404.

    The tempting implementation is "does the product row still exist", which
    would call a suspended shop's product available and link an order line
    straight to a dead page. Availability has to mean reachability, and
    reachability is what the shared filter decides.
    """
    from app.services.inventory_service import available_product_ids

    src = inspect.getsource(available_product_ids)
    assert "customer_visible_product_filters" in src, (
        "available_product_ids must ask the shared rule, not restate it"
    )


def test_order_responses_do_not_claim_availability_they_never_checked():
    """`None` is "not checked", and only `False` says a product is gone."""
    from app.schemas.order import OrderItemRead

    field = OrderItemRead.model_fields["product_available"]
    assert field.default is None, (
        "defaulting to True would mark every unchecked line as live; "
        "defaulting to False would tell shoppers their orders are full of dead products"
    )
