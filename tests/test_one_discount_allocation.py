"""Decision D11: one allocation for every discount, reconciled to the pesewa.

Mirrors Agent 2's r2_finance_e2e.py order ORD-265561:
  v1  3 x 33.33 (99.99)   v2  2 x 45.55 (91.10)   subtotal 191.09
  7 % platform voucher -> 13.38   delivery 2 x 19.00   total 215.71

BIZ-023  each vendor settled on its own was charged the whole 13.38
BIZ-024  a stacked store voucher was spread over every vendor and never counted
BIZ-027  returning a 92.99 line one unit at a time refunded 93.00
BIZ-028  the treasury ledger never booked vendor delivery fees
BIZ-006  (reopen) reversal must equal what settlement credited
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from app.models import Order, OrderItem, Voucher
from app.models.order import OrderPackage
from app.services.discount_allocation import (
    allocate_order_discounts,
    amount_for_units,
    split_pesewas,
    units_portion,
)
from app.services.finance_math import (
    line_paid_amount,
    return_reversal_breakdown,
    vendor_allocation_map,
)

RATE = 0.10


def _cents(value) -> int:
    return int((Decimal(str(value)) * 100).to_integral_value())


def _voucher(db, *, code, scope="platform", store_id=None, discount_type="percent", value=7):
    voucher = Voucher(code=code, title=code, reward_text=code, discount_type=discount_type,
                      discount_value=value, scope=scope, store_id=store_id)
    db.add(voucher)
    db.flush()
    return voucher


def _order(db, shopper, v1, v2, *, promos, discount):
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
        subtotal_amount=191.09, shipping_amount=38.0, discount_amount=discount,
        total_amount=round(191.09 + 38.0 - discount, 2),
        address_full_name="T", address_phone="0200000000", address_street="1 St",
        address_city="Accra", address_region="Greater Accra", payment_type="card", payment_label="Card",
        status="pending_payment", payment_status="pending",
        promotion_breakdown={"applied_promotions": promos},
    )
    order.items.append(OrderItem(product_id="qa-d11-a", title="A", quantity=3, unit_price=33.33,
                                 line_total=99.99, vendor_user_id=v1.id, store_id="store-d11-1"))
    order.items.append(OrderItem(product_id="qa-d11-b", title="B", quantity=2, unit_price=45.55,
                                 line_total=91.10, vendor_user_id=v2.id, store_id="store-d11-2"))
    db.add(order)
    db.flush()
    return order


@pytest.fixture
def parties(db, make_user):
    from app.models import Product, Store

    v1, v2, shopper = make_user(), make_user(), make_user()
    for pid, vendor, store in (("qa-d11-a", v1, "store-d11-1"), ("qa-d11-b", v2, "store-d11-2")):
        if db.get(Store, store) is None:
            db.add(Store(id=store, slug=store, title=store, image_key="qa", vendor_user_id=vendor.id,
                         status="active", is_active=True))
            db.flush()
        if db.get(Product, pid) is None:
            db.add(Product(id=pid, title=pid, price=10, image_key="qa", stock=10, status="active",
                           is_active=True, vendor_user_id=vendor.id))
        else:
            db.get(Product, pid).vendor_user_id = vendor.id
    db.flush()
    return v1, v2, shopper


# --- the arithmetic ------------------------------------------------------------------

def test_split_is_exact_and_capped():
    shares = split_pesewas(1338, {"a": 9999, "b": 9110})
    assert sum(shares.values()) == 1338
    assert split_pesewas(500, {"a": 100, "b": 100}) == {"a": 100, "b": 100}


def test_unit_by_unit_amounts_telescope_to_the_line():
    total = _cents("92.99")
    parts = [units_portion(total, 3, 1, units_before=k) for k in range(3)]
    assert sum(parts) == total
    assert max(parts) - min(parts) <= 1
    assert amount_for_units(total, 3, 3) == total


# --- BIZ-023: platform voucher over two vendors --------------------------------------

def test_platform_voucher_allocates_once_across_both_vendors(db, parties):
    v1, v2, shopper = parties
    voucher = _voucher(db, code=f"D11P{uuid.uuid4().hex[:6]}")
    order = _order(db, shopper, v1, v2, discount=13.38, promos=[
        {"voucher_id": str(voucher.id), "discount_amount": 13.38, "discount_type": "percent", "funding": "vendor"},
    ])
    allocate_order_discounts(db, order)

    assert sum(_cents(item.discount_allocated) for item in order.items) == 1338
    whole = vendor_allocation_map(order, commission_rate=RATE)
    one = vendor_allocation_map(order, vendor_scope={v1.id}, commission_rate=RATE)[v1.id]
    two = vendor_allocation_map(order, vendor_scope={v2.id}, commission_rate=RATE)[v2.id]
    # Settling each package on its own charges each vendor only its share.
    assert _cents(one["discount_share"]) + _cents(two["discount_share"]) == 1338
    assert one == whole[v1.id] and two == whole[v2.id]
    assert _cents(one["gross_amount"]) + _cents(two["gross_amount"]) == _cents("191.09") - 1338


def test_legacy_orders_are_scope_safe_too(db, parties):
    """No stored allocation: the old apportionment, but never within the scope."""
    v1, v2, shopper = parties
    voucher = _voucher(db, code=f"D11L{uuid.uuid4().hex[:6]}")
    order = _order(db, shopper, v1, v2, discount=13.38, promos=[
        {"voucher_id": str(voucher.id), "discount_amount": 13.38, "funding": "vendor"},
    ])
    one = vendor_allocation_map(order, vendor_scope={v1.id}, commission_rate=RATE)[v1.id]
    two = vendor_allocation_map(order, vendor_scope={v2.id}, commission_rate=RATE)[v2.id]
    assert _cents(one["discount_share"]) + _cents(two["discount_share"]) == 1338


# --- BIZ-024: stacked store voucher stays on its store --------------------------------

def test_stacked_store_voucher_lands_only_on_its_store(db, parties):
    v1, v2, shopper = parties
    platform = _voucher(db, code=f"D11A{uuid.uuid4().hex[:6]}", discount_type="fixed", value=20)
    store = _voucher(db, code=f"D11S{uuid.uuid4().hex[:6]}", scope="store", store_id="store-d11-1",
                     discount_type="fixed", value=20)
    from app.models import Product

    db.get(Product, "qa-d11-a").store_id = None  # meta falls back to the line's own store
    order = _order(db, shopper, v1, v2, discount=40.0, promos=[
        {"voucher_id": str(platform.id), "discount_amount": 20.0, "funding": "vendor"},
        {"voucher_id": str(store.id), "discount_amount": 20.0, "funding": "vendor"},
    ])
    # Product rows carry no store here, so pin the store on the product meta.
    db.get(Product, "qa-d11-a").store_id = "store-d11-1"
    db.get(Product, "qa-d11-b").store_id = "store-d11-2"
    db.flush()
    allocate_order_discounts(db, order)

    a, b = order.items
    whole = vendor_allocation_map(order, commission_rate=RATE)
    assert _cents(a.discount_allocated) + _cents(b.discount_allocated) == 4000
    # v2 carries only its pro-rata part of the platform voucher, none of the store's.
    assert _cents(whole[v2.id]["discount_share"]) == split_pesewas(2000, {"a": 9999, "b": 9110})["b"]


def test_every_applied_voucher_holds_a_use_while_the_order_is_open(db, parties):
    from app.models import OrderAppliedVoucher
    from app.services.promotion_service import _counts_for_voucher

    v1, v2, shopper = parties
    secondary = _voucher(db, code=f"D11C{uuid.uuid4().hex[:6]}", scope="store", store_id="store-d11-1",
                         discount_type="fixed", value=5)
    order = _order(db, shopper, v1, v2, discount=5.0, promos=[])
    db.add(OrderAppliedVoucher(order_id=order.id, voucher_id=secondary.id, user_id=shopper.id,
                               voucher_code=secondary.code, discount_amount=5.0))
    db.flush()
    overall, mine = _counts_for_voucher(db, secondary.id, shopper.id)
    assert (overall, mine) == (1, 1)


# --- BIZ-027 / BIZ-006: refunds and reversals read the allocation -------------------

def test_unit_returns_refund_exactly_the_line_and_reverse_exactly_the_settlement(db, parties):
    v1, v2, shopper = parties
    voucher = _voucher(db, code=f"D11R{uuid.uuid4().hex[:6]}")
    order = _order(db, shopper, v1, v2, discount=13.38, promos=[
        {"voucher_id": str(voucher.id), "discount_amount": 13.38, "funding": "vendor"},
    ])
    allocate_order_discounts(db, order)
    a = order.items[0]

    refunds = [line_paid_amount(order, a, 1, units_before=k) for k in range(3)]
    assert sum(_cents(r) for r in refunds) == _cents(a.line_total) - _cents(a.discount_allocated)

    reversals = [return_reversal_breakdown(order, a, 1, commission_rate=RATE, units_before=k) for k in range(3)]
    settled = vendor_allocation_map(order, vendor_scope={v1.id}, commission_rate=RATE)[v1.id]
    assert sum(_cents(r["gross_amount"]) for r in reversals) == _cents(settled["gross_amount"])


# --- BIZ-028: the treasury ledger books delivery fees ----------------------------------

def test_ledger_liability_matches_what_vendors_are_credited(db, parties):
    from sqlalchemy import select

    from app.controllers import finance_controller
    from app.models.payment import PaymentTransaction, PlatformLedgerEntry

    v1, v2, shopper = parties
    voucher = _voucher(db, code=f"D11T{uuid.uuid4().hex[:6]}")
    order = _order(db, shopper, v1, v2, discount=13.38, promos=[
        {"voucher_id": str(voucher.id), "discount_amount": 13.38, "funding": "vendor"},
    ])
    allocate_order_discounts(db, order)
    for number, vendor in enumerate((v1, v2), start=1):
        db.add(OrderPackage(order_id=order.id, vendor_user_id=vendor.id, package_number=number,
                            delivery_fee=19.0))
    txn = PaymentTransaction(order_id=order.id, user_id=shopper.id, provider="simulated",
                             reference=f"REF-{uuid.uuid4().hex[:10]}", amount_subunit=21571, status="paid")
    db.add(txn)
    db.flush()
    db.refresh(order)

    finance_controller.record_payment_collection(db, order, txn, processor_fee_amount=0)
    entries = {e.kind: e.amount for e in db.scalars(
        select(PlatformLedgerEntry).where(PlatformLedgerEntry.order_id == order.id)).all()}

    received = _cents(entries["customer_payment_received"])
    reserved = _cents(entries["vendor_liability_reserved"]) + _cents(entries["vendor_delivery_fee_reserved"])
    commission = _cents(entries.get("platform_commission_earned", 0))
    assert received == 21571
    assert reserved + commission == received
    assert _cents(entries["vendor_delivery_fee_reserved"]) == 3800


def test_paying_redeems_every_applied_voucher(db, parties):
    from sqlalchemy import select

    from app.controllers.order_controller import _redeem_order_vouchers
    from app.models import OrderAppliedVoucher, VoucherRedemption

    v1, v2, shopper = parties
    first = _voucher(db, code=f"D11X{uuid.uuid4().hex[:6]}", discount_type="fixed", value=5)
    second = _voucher(db, code=f"D11Y{uuid.uuid4().hex[:6]}", scope="store", store_id="store-d11-1",
                      discount_type="fixed", value=5)
    order = _order(db, shopper, v1, v2, discount=10.0, promos=[])
    order.voucher_id, order.voucher_code = first.id, first.code
    for voucher in (first, second):
        db.add(OrderAppliedVoucher(order_id=order.id, voucher_id=voucher.id, user_id=shopper.id,
                                   voucher_code=voucher.code, discount_amount=5.0))
    db.flush()

    _redeem_order_vouchers(db, shopper, order)
    _redeem_order_vouchers(db, shopper, order)  # a replayed webhook adds nothing
    db.flush()
    redeemed = sorted(r.voucher_code for r in db.scalars(
        select(VoucherRedemption).where(VoucherRedemption.order_id == order.id)).all())
    assert redeemed == sorted([first.code, second.code])
