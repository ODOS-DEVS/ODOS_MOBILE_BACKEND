"""What a shop card says about delivery is what checkout charges."""

from dataclasses import replace

import pytest

from app.models import Store
from app.services.distance_pricing import DistanceTerms
from app.services.package_pricing_service import (
    DEFAULT_DELIVERY_CONFIG,
    PackageGroup,
    annotate_store_delivery,
    quote_package,
)


@pytest.mark.parametrize(
    ("threshold", "fee", "badge", "shown"),
    [(0, 1, "Free delivery", 0), (300, 30, "Free over GH₵300", 30), (300, 0, "Free delivery", 0)],
)
def test_the_card_and_checkout_agree(threshold, fee, badge, shown):
    config = replace(DEFAULT_DELIVERY_CONFIG, free_shipping_threshold=threshold, economy_fee=fee)
    store = Store(id="st", slug="st", title="Shop", image_key="x")
    annotate_store_delivery(store, config)
    quote = quote_package(PackageGroup(None, "st", "Shop", store, 1.0), "economy", config)
    assert (store.delivery_badge, store.delivery_fee_from) == (badge, shown)
    assert quote.delivery_fee == shown


@pytest.mark.parametrize(
    ("limit", "fee", "odos", "badge", "shown"),
    [
        (None, None, None, None, 12),
        (None, None, 299, "Free over GH₵299", 12),
        (150, 9, 299, "Free over GH₵150", 9),
        (0, 9, None, "Free delivery", 0),
        (None, 0, None, "Free delivery", 0),
    ],
)
def test_the_card_follows_distance_prices(limit, fee, odos, badge, shown):
    store = Store(id="st", slug="st", title="Shop", image_key="x", free_delivery_threshold=limit, delivery_fee_economy=fee)
    annotate_store_delivery(store, DEFAULT_DELIVERY_CONFIG, DistanceTerms(odos_free_over=odos))
    assert (store.delivery_badge, store.delivery_fee_from) == (badge, shown)
