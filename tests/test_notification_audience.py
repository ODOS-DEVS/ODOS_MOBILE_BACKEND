"""A shopper's bell shows a shopper's business.

The audit found an account whose vendor application is *suspended* being shown
"New order received -- tap to fulfil now" and "added GHS 0.99 to your vendor
wallet", in the same feed as its own order updates, while the Seller Center
told the same person their vendor role was suspended.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

from app.controllers.notification_controller import (
    _is_approved_vendor,
    _notification_events_query,
)
from app.models.vendor import VendorStatus
from app.services.notification_audience import SHOPPER, VENDOR, audience_for


def test_shop_business_is_vendor_business():
    for kind in (
        "vendor_order_received",
        "vendor_low_stock",
        "sale_settlement",
        "withdrawal_requested",
        "customer_payment_received",
        "booking_earning",
    ):
        assert audience_for(kind) == VENDOR, kind


def test_a_shoppers_own_events_stay_theirs():
    for kind in (
        "order_placed",
        "order_delivered",
        "order_refund_successful",
        "wallet_topup",
        "voucher_expiring_soon",
        "password_changed",
    ):
        assert audience_for(kind) == SHOPPER, kind


def test_an_unknown_kind_stays_with_the_shopper():
    """The safe direction. A misfiled vendor event is visibly odd; a misfiled
    shopper event is an order update nobody ever sees."""
    assert audience_for("something_invented_next_year") == SHOPPER
    assert audience_for("") == SHOPPER


def test_a_new_vendor_prefix_is_filed_without_editing_the_list():
    assert audience_for("vendor_anything_at_all") == VENDOR


def test_only_a_currently_approved_vendor_counts():
    for status in (VendorStatus.PENDING, VendorStatus.REJECTED, VendorStatus.SUSPENDED):
        assert _is_approved_vendor(SimpleNamespace(vendor_status=status)) is False
    assert _is_approved_vendor(SimpleNamespace(vendor_status=VendorStatus.APPROVED)) is True
    assert _is_approved_vendor(SimpleNamespace(vendor_status=None)) is False


def test_the_feed_filters_on_both_the_set_and_the_prefix():
    # The rule now lives in `_audience_filter`, shared by the list and both
    # counts (INT-001); the list must still go through it.
    from app.controllers.notification_controller import _audience_filter

    assert "_audience_filter" in inspect.getsource(_notification_events_query)
    src = inspect.getsource(_audience_filter)
    assert "VENDOR_KINDS" in src
    assert "vendor_%" in src, "the prefix rule must apply at read time too"
