"""Decision D3: refunds follow what was paid; reversals equal what was settled.

BIZ-005  return refunds used unit price, ignoring the voucher: a 200 + 300
         basket with GHS 50 off refunded 500 into a spendable wallet
BIZ-006  the vendor reversal spread a store-scoped voucher across both stores,
         so the funding store was over-charged and the other kept part of a
         refunded sale
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.services.finance_math import (
    line_paid_amount,
    return_reversal_breakdown,
    vendor_allocation_map,
)

V1, V2 = uuid.uuid4(), uuid.uuid4()


def _order(*, discount=50.0, breakdown=None):
    shirt = SimpleNamespace(vendor_user_id=V1, store_id="store-a", line_total=200.0, quantity=1, unit_price=200.0)
    bag = SimpleNamespace(vendor_user_id=V2, store_id="store-b", line_total=300.0, quantity=1, unit_price=300.0)
    order = SimpleNamespace(items=[shirt, bag], subtotal_amount=500.0, discount_amount=discount,
                            promotion_breakdown=breakdown, total_amount=500.0 - discount + 19)
    return order, shirt, bag


def test_store_voucher_reversal_equals_settlement_for_each_vendor():
    order, shirt, bag = _order()
    settled = vendor_allocation_map(order, voucher_store_id="store-a", commission_rate=0.1)
    for vendor, item in ((V1, shirt), (V2, bag)):
        reversal = return_reversal_breakdown(order, item, 1, commission_rate=0.1, voucher_store_id="store-a")
        assert reversal["gross_amount"] == settled[vendor]["gross_amount"]
        assert reversal["net_amount"] == settled[vendor]["net_amount"]
    # The store that funded the voucher absorbs all of it; the other none.
    assert settled[V1]["gross_amount"] == 150.0
    assert settled[V2]["gross_amount"] == 300.0


def test_basket_voucher_reversal_also_matches_settlement():
    order, shirt, bag = _order()
    settled = vendor_allocation_map(order, commission_rate=0.1)
    total = sum(
        return_reversal_breakdown(order, item, 1, commission_rate=0.1)["gross_amount"] for item in (shirt, bag)
    )
    assert total == pytest.approx(sum(a["gross_amount"] for a in settled.values()))


def test_return_refund_is_what_was_paid_for_the_goods():
    order, shirt, bag = _order()
    paid = line_paid_amount(order, shirt, 1, voucher_store_id="store-a") + line_paid_amount(
        order, bag, 1, voucher_store_id="store-a"
    )
    assert paid == 450.0           # 500 of goods less the 50 voucher, never 500
    assert line_paid_amount(order, shirt, 1, voucher_store_id="store-a") == 150.0


def test_partial_quantity_is_pro_rated():
    item = SimpleNamespace(vendor_user_id=V1, store_id="s", line_total=300.0, quantity=3, unit_price=100.0)
    order = SimpleNamespace(items=[item], subtotal_amount=300.0, discount_amount=30.0,
                            promotion_breakdown=None, total_amount=270.0)
    assert line_paid_amount(order, item, 1) == 90.0


def test_platform_funded_discount_lowers_the_shoppers_refund_but_not_the_reversal():
    breakdown = {"applied_promotions": [{"funding": "platform", "discount_amount": 50.0}]}
    order, shirt, _ = _order(breakdown=breakdown)
    # Shopper paid 200 - 20 (their share of the loyalty discount) for the shirt...
    assert line_paid_amount(order, shirt, 1) == 180.0
    # ...but the vendor was settled at full value, so that is what comes back.
    assert return_reversal_breakdown(order, shirt, 1, commission_rate=0.0)["gross_amount"] == 200.0


# --- through the return workflow --------------------------------------------------

@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.services.return_request_service as svc

    for name in ("reverse_vendor_wallet_for_return_request", "record_refund_adjustments",
                 "credit_customer_wallet_for_return", "reverse_order_loyalty_points"):
        if hasattr(svc, name):
            monkeypatch.setattr(svc, name, lambda *_a, **_k: None)


def _delivered_voucher_order(db, make_user):
    from app.models import Order, OrderItem, ReturnRequest

    shopper = make_user()
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
        subtotal_amount=500, discount_amount=50, shipping_amount=19, total_amount=469,
        address_full_name="T", address_phone="0", address_street="1", address_city="Accra",
        address_region="Greater Accra", payment_type="card", payment_label="Card",
        status="delivered", payment_status="paid",
    )
    from app.models import Product

    products = []
    for title, price in (("Shirt", 200), ("Bag", 300)):
        product = Product(id=f"qa-d3-{uuid.uuid4().hex[:10]}", title=title, price=price,
                          image_key="qa", stock=5, status="active", is_active=True)
        db.add(product)
        products.append(product)
    db.flush()
    shirt = OrderItem(product_id=products[0].id, title="Shirt", quantity=1, unit_price=200, line_total=200)
    bag = OrderItem(product_id=products[1].id, title="Bag", quantity=1, unit_price=300, line_total=300)
    order.items.extend([shirt, bag])
    db.add(order)
    db.flush()
    requests = []
    for item in (shirt, bag):
        request = ReturnRequest(order_id=order.id, order_item_id=item.id, user_id=shopper.id,
                                request_type="refund", status="received", quantity=1, reason="Too small",
                                received_at=datetime.now(UTC),
                                refund_amount=float(item.unit_price))   # legacy: sticker price stored
        db.add(request)
        requests.append(request)
    db.flush()
    return order, requests


def test_refunding_both_returns_never_exceeds_what_was_paid(db, make_user):
    from app.services.return_request_service import apply_return_request_status_change

    order, requests = _delivered_voucher_order(db, make_user)
    for request in requests:
        apply_return_request_status_change(
            db, str(request.id), status="refunded", note=None, refund_amount=None,
            reviewed_by_user_id=None, max_refund_amount=None,
        )
    amounts = [round(r.refund_amount, 2) for r in requests]
    assert amounts == [180.0, 270.0]     # 50 off spread by value
    assert sum(amounts) <= order.total_amount


def test_an_admin_cannot_refund_more_than_was_paid(db, make_user):
    from app.services.return_request_service import ReturnRequestError, apply_return_request_status_change

    _, requests = _delivered_voucher_order(db, make_user)
    with pytest.raises(ReturnRequestError) as caught:
        apply_return_request_status_change(
            db, str(requests[0].id), status="refunded", note=None, refund_amount=200.0,
            reviewed_by_user_id=None, max_refund_amount=200.0,
        )
    assert "180.00" in str(caught.value)


def test_a_part_refund_takes_only_that_part_back_from_the_shop(db, make_user):
    """The shop used to lose the whole sale while the customer got half of it."""
    from app.services.return_request_service import refunded_share

    order, (shirt_return, _) = _delivered_voucher_order(db, make_user)
    shirt_return.refund_amount = 90.0          # 180 was paid for it
    share = refunded_share(db, shirt_return)
    assert share == 0.5
    whole = return_reversal_breakdown(order, shirt_return.order_item, 1, commission_rate=0.01)
    half = return_reversal_breakdown(order, shirt_return.order_item, 1, commission_rate=0.01, share=share)
    assert half == {name: round(amount / 2, 2) for name, amount in whole.items()}
    shirt_return.refund_amount = 180.0
    assert refunded_share(db, shirt_return) == 1.0
