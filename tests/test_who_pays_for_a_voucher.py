"""Whoever makes the offer pays for it: ODOS its own vouchers, a shop its own."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.services.finance_math import vendor_allocation_map
from app.services.promotion_engine import _quote_to_applied

SHOP = uuid.uuid4()


def _applied(owner_type, scope="odos", store_id=None):
    voucher = SimpleNamespace(
        id=uuid.uuid4(), code="SAVE10", title="Save", discount_type="fixed",
        owner_type=owner_type, scope=scope, store_id=store_id,
    )
    return _quote_to_applied(SimpleNamespace(voucher=voucher, discount_amount=10.0, eligible_subtotal_amount=100.0))


@pytest.mark.parametrize(
    ("owner_type", "scope", "store_id", "payer"),
    [
        ("platform", "odos", None, "platform"),
        ("platform", "store", "shop-1", "platform"),
        ("vendor", "store", "shop-1", "vendor"),
        (None, "store", "shop-1", "vendor"),
        (None, "odos", None, "platform"),
    ],
)
def test_the_one_who_made_the_offer_pays(owner_type, scope, store_id, payer):
    assert _applied(owner_type, scope, store_id).funding == payer


@pytest.mark.parametrize(("owner_type", "gross"), [("platform", 100.0), ("vendor", 90.0)])
def test_a_shop_is_paid_in_full_when_odos_gave_the_discount(owner_type, gross):
    promo = _applied(owner_type)
    order = SimpleNamespace(
        items=[SimpleNamespace(vendor_user_id=SHOP, store_id="shop-1", line_total=100.0)],
        subtotal_amount=100.0,
        discount_amount=10.0,
        promotion_breakdown={"applied_promotions": [{"discount_amount": 10.0, "funding": promo.funding}]},
    )
    assert vendor_allocation_map(order, commission_rate=0.01)[SHOP]["gross_amount"] == gross
