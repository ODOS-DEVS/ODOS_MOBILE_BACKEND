"""The delivery ladder: a faster tier must never cost less than a slower one."""
from types import SimpleNamespace

import pydantic
import pytest
from fastapi import HTTPException

from app.controllers.vendor_controller import _reject_inverted_delivery_tiers as check
from app.schemas.delivery_settings import AdminDeliverySettingsUpdate

CONFIG = SimpleNamespace(economy_fee=19.0, express_fee=29.0, same_day_fee=49.0)

def store(economy=None, express=None, same_day=None):
    return SimpleNamespace(
        delivery_fee_economy=economy,
        delivery_fee_express=express,
        delivery_fee_same_day=same_day,
    )

def test_ladder_in_order_saves():
    check({"economy_fee": 10, "express_fee": 20, "same_day_fee": 30}, store(), CONFIG)

def test_equal_tiers_allowed():
    """A shop charging one flat rate is coherent, just not differentiated."""
    check({"economy_fee": 20, "express_fee": 20, "same_day_fee": 20}, store(), CONFIG)

def test_same_day_cheaper_than_express_refused():
    with pytest.raises(HTTPException) as e:
        check({"economy_fee": 10, "express_fee": 40, "same_day_fee": 20}, store(), CONFIG)
    assert e.value.status_code == 400
    assert "Same-day" in e.value.detail and "Express" in e.value.detail

def test_partial_save_checked_against_stored_override():
    """The case that motivated merging: a lone express fee under a stored economy fee."""
    with pytest.raises(HTTPException):
        check({"express_fee": 5}, store(economy=19.0), CONFIG)

def test_partial_save_checked_against_platform_default():
    """No stored override: the default is what the shopper would be charged."""
    with pytest.raises(HTTPException):
        check({"same_day_fee": 1}, store(), CONFIG)

def test_toggle_only_save_not_policed():
    """A pre-existing violation must not block turning a tier off."""
    check({"same_day_enabled": False}, store(economy=50.0, express=10.0, same_day=10.0), CONFIG)

def test_threshold_only_save_not_policed():
    check({"free_delivery_threshold": 100}, store(economy=50.0, express=10.0), CONFIG)

def test_clearing_a_fee_falls_back_to_default_and_is_checked():
    """None clears to the platform default, so 49 is what gets compared."""
    check({"same_day_fee": None}, store(economy=19.0, express=29.0), CONFIG)
    with pytest.raises(HTTPException):
        check({"express_fee": None}, store(economy=40.0), CONFIG)


def test_by_distance_only_the_shops_own_prices_are_compared():
    """An empty Express box is no reason to refuse a day price above its flat default."""
    check({"economy_fee": 40, "express_fee": None, "same_day_fee": None}, store(), CONFIG, by_distance=True)
    check({"economy_fee": 40}, store(same_day=45.0), CONFIG, by_distance=True)
    with pytest.raises(HTTPException) as e:
        check({"economy_fee": 40, "same_day_fee": 30}, store(), CONFIG, by_distance=True)
    assert "Same-day" in e.value.detail and "Economy" in e.value.detail
    with pytest.raises(HTTPException):
        check({"economy_fee": 40}, store(express=30.0), CONFIG, by_distance=True)


def test_admin_defaults_must_climb_too():
    """Every shop inherits these, so an inverted default is the worse version."""
    base = {
        "free_shipping_threshold": 200,
        "same_day_cutoff_hour": 12,
        "economy_title": "Economy",
        "economy_eta": "3-5 days",
        "express_title": "Express",
        "express_eta": "1-2 days",
        "same_day_title": "Same-day",
        "same_day_eta": "Today",
    }
    AdminDeliverySettingsUpdate(**base, economy_fee=19, express_fee=29, same_day_fee=49)
    with pytest.raises(pydantic.ValidationError):
        AdminDeliverySettingsUpdate(**base, economy_fee=19, express_fee=29, same_day_fee=5)
