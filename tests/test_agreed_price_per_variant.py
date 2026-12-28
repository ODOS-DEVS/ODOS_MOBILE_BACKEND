"""A price agreed for one size and colour buys only that size and colour.

Prices used to be looked up by product, so one agreement on the red shirt also
priced a blue one in the same order, in any quantity, and an honest order with
both was refused.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from test_provider_projects import _store

from app.controllers.order_controller import _why_the_price_differs
from app.models import Product, Voucher
from app.models.negotiation import NegotiationAgreement, PriceNegotiation
from app.schemas.order import OrderItemCreate
from app.services.pricing_service import compute_server_subtotal, line_key
from app.services.promotion_engine import calculate_voucher_quote


@pytest.fixture
def deal(db, make_user):
    shopper, vendor = make_user(), make_user(role="vendor")
    store = _store(db, vendor)
    product = Product(
        id=f"p-{uuid.uuid4().hex[:10]}", title="Shirt", category="Clothes", price=200, stock=90,
        status="active", is_active=True, image_key="k.jpg", store_id=store.id, vendor_user_id=vendor.id,
    )
    db.add(product)
    db.flush()
    talk = PriceNegotiation(
        reference=f"NEG-{uuid.uuid4().hex[:6]}", product_id=product.id, store_id=store.id,
        customer_user_id=shopper.id, vendor_user_id=vendor.id, listed_unit_price=200,
        status="accepted",
    )
    db.add(talk)
    db.flush()
    db.add(NegotiationAgreement(
        reference=f"AGR-{uuid.uuid4().hex[:6]}", negotiation_id=talk.id, product_id=product.id,
        vendor_user_id=vendor.id, customer_user_id=shopper.id, selected_color="Red", selected_size="M",
        listed_unit_price=200, agreed_unit_price=100, quantity=2, status="accepted",
        accepted_at=datetime.now(UTC), expires_at=datetime.now(UTC) + timedelta(days=1),
    ))
    db.flush()

    def line(color, size, price, quantity=1):
        return OrderItemCreate(
            product_id=product.id, title="Shirt", quantity=quantity, unit_price=price,
            selected_color=color, selected_size=size,
        )

    return shopper, line


@pytest.mark.parametrize("agreed_first", [True, False])
def test_each_line_has_its_own_price(db, deal, agreed_first):
    shopper, line = deal
    red, blue = line("Red", "M", 100, 2), line("Blue", "M", 200, 3)
    lines = [red, blue] if agreed_first else [blue, red]
    subtotal, prices = compute_server_subtotal(db, lines, user_id=shopper.id)
    assert subtotal == 2 * 100 + 3 * 200
    assert prices[line_key(red)].sale_price == 100
    assert prices[line_key(blue)].sale_price == 200


def test_another_size_at_the_agreed_price_says_why_not(db, deal):
    shopper, line = deal
    wrong = line("Red", "L", 100)
    _, prices = compute_server_subtotal(db, [wrong], user_id=shopper.id)
    message = _why_the_price_differs(db, shopper, wrong, prices[line_key(wrong)])
    assert "only for Red, M" in message


def test_a_percentage_is_taken_off_the_agreed_price(db, deal):
    shopper, line = deal
    db.add(Voucher(
        code="TENOFF", title="Ten", reward_text="10% off", scope="odos", discount_type="percent", discount_value=10,
        availability="auto", is_active=True,
    ))
    db.flush()
    quote = calculate_voucher_quote(db, shopper, "TENOFF", [line("Red", "M", 100, 2)], 0)
    assert (quote.subtotal_amount, quote.discount_amount) == (200, 20)
