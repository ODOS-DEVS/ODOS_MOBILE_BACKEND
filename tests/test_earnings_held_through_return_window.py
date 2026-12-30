"""Decision D4: earnings are withdrawable only after the return window (BIZ-007).

A vendor was credited on delivery and could withdraw the same minute; a
shopper's return was then refunded from money already paid out, leaving the
wallet at -148.50 with no way to recover it.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.controllers import wallet_controller as wc
from app.core.config import settings
from app.models import Order, OrderItem, Product, ReturnRequest, VendorWallet, VendorWalletTransaction


@pytest.fixture
def vendor_wallet(db, make_user):
    vendor = make_user("vendor")
    wallet = VendorWallet(vendor_user_id=vendor.id, available_balance=0)
    db.add(wallet)
    db.flush()
    return vendor, wallet


def _settled_order(db, make_user, vendor, wallet, *, amount: float, age_days: float) -> Order:
    product = Product(id=f"qa-d4-{uuid.uuid4().hex[:10]}", title="Basket", price=amount,
                      image_key="qa", stock=1, status="active", is_active=True, vendor_user_id=vendor.id)
    db.add(product)
    shopper = make_user()
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
        subtotal_amount=amount, total_amount=amount, address_full_name="T", address_phone="0",
        address_street="1", address_city="Accra", address_region="Greater Accra",
        payment_type="card", payment_label="Card", status="delivered", payment_status="paid",
    )
    order.items.append(OrderItem(product_id=product.id, title="Basket", quantity=1, unit_price=amount,
                                 line_total=amount, vendor_user_id=vendor.id))
    db.add(order)
    db.flush()
    db.add(VendorWalletTransaction(
        wallet_id=wallet.id, vendor_user_id=vendor.id, order_id=order.id, kind="sale_settlement",
        title="Sale", amount=amount, balance_after=float(wallet.available_balance or 0) + amount,
        created_at=datetime.now(UTC) - timedelta(days=age_days),
    ))
    wallet.available_balance = float(wallet.available_balance or 0) + amount
    db.flush()
    return order


def test_fresh_earnings_are_held(db, make_user, vendor_wallet):
    vendor, wallet = vendor_wallet
    _settled_order(db, make_user, vendor, wallet, amount=167.5, age_days=0)
    assert wc.held_vendor_earnings(db, vendor.id) == 167.5
    assert wc.withdrawable_balance(db, wallet) == 0.0


def test_earnings_past_the_window_are_free(db, make_user, vendor_wallet):
    vendor, wallet = vendor_wallet
    _settled_order(db, make_user, vendor, wallet, amount=100, age_days=settings.return_window_days + 1)
    _settled_order(db, make_user, vendor, wallet, amount=40, age_days=1)
    assert wc.withdrawable_balance(db, wallet) == 100.0


def test_an_open_return_holds_an_old_order(db, make_user, vendor_wallet):
    vendor, wallet = vendor_wallet
    order = _settled_order(db, make_user, vendor, wallet, amount=80, age_days=settings.return_window_days + 5)
    db.add(ReturnRequest(order_id=order.id, order_item_id=order.items[0].id, user_id=order.user_id,
                         request_type="refund", status="requested", quantity=1, reason="Damaged"))
    db.flush()
    assert wc.withdrawable_balance(db, wallet) == 0.0


def test_a_reversal_already_taken_is_not_held_twice(db, make_user, vendor_wallet):
    vendor, wallet = vendor_wallet
    order = _settled_order(db, make_user, vendor, wallet, amount=100, age_days=1)
    db.add(VendorWalletTransaction(wallet_id=wallet.id, vendor_user_id=vendor.id, order_id=order.id,
                                   kind="refund_reversal", title="Refund", amount=-100,
                                   balance_after=0))
    wallet.available_balance -= 100
    db.flush()
    assert wc.held_vendor_earnings(db, vendor.id) == 0.0


def test_withdrawing_held_earnings_is_refused(db, make_user, vendor_wallet, monkeypatch):
    vendor, wallet = vendor_wallet
    _settled_order(db, make_user, vendor, wallet, amount=167.5, age_days=0)
    wallet.payout_method_type = "mobile_money"
    wallet.payout_account_name = "QA"
    wallet.payout_account_number = "0240000000"
    db.flush()
    import app.controllers.vendor_controller as vendor_controller
    import app.services.store_verification_service as verification
    from app.models.user import VendorStatus

    vendor.vendor_status = VendorStatus.APPROVED
    db.flush()
    monkeypatch.setattr(verification, "require_verified_for_withdrawal", lambda *_a, **_k: None)
    monkeypatch.setattr(vendor_controller, "get_vendor_store", lambda *_a, **_k: None)
    with pytest.raises(HTTPException) as caught:
        wc.create_vendor_withdrawal_request(db, vendor, SimpleNamespace(amount=156.8))
    assert caught.value.status_code == 400
    assert "return window" in caught.value.detail
    db.refresh(wallet)
    assert wallet.available_balance == 167.5


def test_the_wallet_read_shows_held_and_withdrawable(db, make_user, vendor_wallet):
    vendor, wallet = vendor_wallet
    _settled_order(db, make_user, vendor, wallet, amount=50, age_days=0)
    _settled_order(db, make_user, vendor, wallet, amount=30, age_days=settings.return_window_days + 1)
    read = wc._serialize_vendor_wallet(wallet, recent_transactions=[])
    assert read.available_balance == 80
    assert read.held_balance == 50
    assert read.withdrawable_balance == 30
    assert read.earnings_hold_days == settings.return_window_days


# --- D14: the hold runs from the order's last delivery (BIZ-007 bypass) ---------------

def test_an_early_package_is_held_until_the_whole_order_is_delivered(db, make_user, vendor_wallet):
    """ORD-779911: hy's package settled 15 days ago, the other arrived today."""
    vendor, wallet = vendor_wallet
    order = _settled_order(db, make_user, vendor, wallet, amount=68.5, age_days=settings.return_window_days + 1)
    order.status = "processing"  # another vendor's package is still on its way
    order.delivered_at = None
    db.flush()
    assert wc.withdrawable_balance(db, wallet) == 0.0

    order.status = "delivered"
    order.delivered_at = datetime.now(UTC)  # the last package lands today
    db.flush()
    assert wc.withdrawable_balance(db, wallet) == 0.0

    order.delivered_at = datetime.now(UTC) - timedelta(days=settings.return_window_days + 1)
    db.flush()
    assert wc.withdrawable_balance(db, wallet) == 68.5


def test_a_cancelled_remainder_does_not_hold_forever(db, make_user, vendor_wallet):
    vendor, wallet = vendor_wallet
    order = _settled_order(db, make_user, vendor, wallet, amount=50, age_days=settings.return_window_days + 1)
    order.status, order.delivered_at = "cancelled", None
    db.flush()
    assert wc.withdrawable_balance(db, wallet) == 50.0


def test_the_seller_is_told_the_day_every_held_order_is_due(db, make_user, vendor_wallet):
    """The app used to work this out from the last dozen entries and named the wrong day."""
    vendor, wallet = vendor_wallet
    window = settings.return_window_days
    oldest = _settled_order(db, make_user, vendor, wallet, amount=30, age_days=window - 1)
    for _ in range(14):
        _settled_order(db, make_user, vendor, wallet, amount=5, age_days=1)
    _settled_order(db, make_user, vendor, wallet, amount=9, age_days=window + 1)
    returning = _settled_order(db, make_user, vendor, wallet, amount=80, age_days=2)
    db.add(ReturnRequest(order_id=returning.id, order_item_id=returning.items[0].id, user_id=returning.user_id,
                         request_type="refund", status="requested", quantity=1, reason="Damaged"))
    db.flush()

    releases = wc.upcoming_vendor_releases(db, vendor.id)
    assert releases[0].order_number == oldest.order_number
    assert abs(releases[0].release_at - datetime.now(UTC) - timedelta(days=1)) < timedelta(minutes=5)
    assert len(releases) == 15
    # The one being returned is held too, but nobody can say until when.
    assert wc.held_vendor_earnings(db, vendor.id) == sum(release.amount for release in releases) + 80


@pytest.mark.parametrize("method, number", [
    ("mobile_money", "1234"), ("mobile_money", "abcd"), ("mobile_money", "0302123456"),
    ("bank_transfer", "abcdefgh"), ("bank_transfer", "12"),
])
def test_a_number_nobody_can_be_paid_on_is_refused(method, number):
    with pytest.raises(HTTPException) as refused:
        wc._payout_account_number(method, number)
    assert refused.value.status_code == 422


def test_a_payout_number_is_kept_as_it_will_be_paid():
    assert wc._payout_account_number("mobile_money", "+233 24 123 4567") == "0241234567"
    assert wc._payout_account_number("bank_transfer", "1441 0000-81234") == "1441000081234"
