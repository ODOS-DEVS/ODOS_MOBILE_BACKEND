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
