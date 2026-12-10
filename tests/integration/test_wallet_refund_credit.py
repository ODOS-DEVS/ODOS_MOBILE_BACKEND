"""Paying a refund into a wallet, exercised for real against Postgres.

This path shipped broken. The idempotency guard used `.astext`, a JSONB-only
operator, on a column declared JSON — so it raised AttributeError before any SQL
ran, and every settle returned "Something went wrong on our end."

CI was green throughout, because the unit tests for both callers mocked
credit_customer_wallet_for_order_refund out. They tested around the broken
function rather than through it, which is the only reason this reached staging.

These run the real query against a real database.
"""

from __future__ import annotations

import uuid

from tests.conftest import requires_db

pytestmark = requires_db


def _order(db, buyer):
    from app.models import Order

    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}",
        user_id=buyer.id,
        subtotal_amount=150.0,
        total_amount=180.0,
        payment_status="paid",
        payment_type="momo",
        payment_label="Test payment method",
        address_full_name="Test Recipient",
        address_phone="+233500000000",
        address_street="Test Street",
        address_city="Accra",
        address_region="Greater Accra",
    )
    db.add(order)
    db.flush()
    return order


def _refund(db, order, amount=180.0):
    from app.models import OrderRefund

    refund = OrderRefund(
        reference=f"RFD-{uuid.uuid4().hex[:8].upper()}",
        order_id=order.id,
        amount=amount,
        status="pending",
    )
    db.add(refund)
    db.flush()
    return refund


def test_the_money_reaches_the_shoppers_wallet(db, make_user):
    from app.controllers.customer_wallet_controller import (
        credit_customer_wallet_for_order_refund,
        get_or_create_customer_wallet,
    )

    buyer = make_user()
    refund = _refund(db, _order(db, buyer), amount=180.0)

    before = get_or_create_customer_wallet(db, buyer.id).available_balance
    transaction = credit_customer_wallet_for_order_refund(db, refund)
    db.flush()

    assert transaction is not None
    assert transaction.amount == 180.0
    after = get_or_create_customer_wallet(db, buyer.id).available_balance
    assert round(after - before, 2) == 180.0


def test_the_same_refund_cannot_be_paid_twice(db, make_user):
    """The guard that was crashing. Exercised against real SQL, not mocked away."""
    from app.controllers.customer_wallet_controller import (
        credit_customer_wallet_for_order_refund,
        get_or_create_customer_wallet,
    )

    buyer = make_user()
    refund = _refund(db, _order(db, buyer), amount=90.0)

    first = credit_customer_wallet_for_order_refund(db, refund)
    db.flush()
    balance_after_first = get_or_create_customer_wallet(db, buyer.id).available_balance

    second = credit_customer_wallet_for_order_refund(db, refund)
    db.flush()

    assert first is not None
    assert second is None, "a second credit would double the refund"
    assert get_or_create_customer_wallet(db, buyer.id).available_balance == balance_after_first


def test_a_zero_refund_pays_nothing(db, make_user):
    from app.controllers.customer_wallet_controller import credit_customer_wallet_for_order_refund

    buyer = make_user()
    refund = _refund(db, _order(db, buyer), amount=0.0)

    assert credit_customer_wallet_for_order_refund(db, refund) is None


def test_settling_end_to_end_records_the_wallet_transaction_as_the_reference(db, make_user):
    """The whole point: evidence ODOS generated, not a reference someone typed."""
    from app.controllers.order_cancellation_controller import settle_refund_to_wallet

    buyer, admin = make_user(), make_user(role="admin")
    refund = _refund(db, _order(db, buyer), amount=180.0)

    settled = settle_refund_to_wallet(db, admin, refund.id)

    assert settled.status == "successful"
    assert settled.provider_reference.startswith("wallet:")
    assert settled.confirmed_at is not None
