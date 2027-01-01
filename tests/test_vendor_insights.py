"""Seller-centre insights and order counters.

The richer dashboard compares a window with the one before it, splits new and
returning customers, and times how fast a shop confirms and dispatches. The
Orders page loads by queue as the vendor scrolls, so its counters have to come
from the server rather than from whichever rows happen to be loaded.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_wallet_paid_cancellations_refund_to_wallet import _paid_order

from app.controllers.vendor.insights import (
    VENDOR_ORDER_OVERDUE_MINUTES,
    build_order_summary,
    build_vendor_insights,
    filter_and_sort_by_queue,
)

NOW = datetime(2026, 6, 17, 15, 0, tzinfo=UTC)  # a Wednesday
TODAY = NOW.replace(hour=0, minute=0, second=0, microsecond=0)


def _order(*, placed, status="delivered", total=100.0, phone="0200000001", city="Accra",
           quantity=1, paid=None, cancellation_status="none"):
    return SimpleNamespace(
        placed_at=placed,
        created_at=placed,
        paid_at=paid,
        status=status,
        total_amount=total,
        customer_phone=phone,
        customer_name="Ama",
        address_city=city,
        items=[SimpleNamespace(quantity=quantity)],
        cancellation_status=cancellation_status,
    )


def test_insights_compare_the_window_with_the_one_before():
    sold = [
        _order(placed=TODAY, total=100, phone="A", quantity=2),
        _order(placed=TODAY - timedelta(days=2), total=50, phone="B", city="kumasi"),
        _order(placed=TODAY - timedelta(days=3), total=30, phone="A"),
        # Previous 7-day window.
        _order(placed=TODAY - timedelta(days=9), total=40, phone="C"),
        # Pending is not a sale yet.
        _order(placed=TODAY, total=999, phone="D", status="pending"),
    ]
    every = [*sold, _order(placed=TODAY, total=70, phone="E", status="cancelled")]

    insight = build_vendor_insights(
        sold=sold, every=every, period="7d", period_days=7, now=NOW,
        confirm_minutes=[10, 20], dispatch_hours=[],
    )

    assert insight.period_sales == 180
    assert insight.period_orders == 3
    assert insight.previous_period_sales == 40
    assert insight.previous_period_orders == 1
    assert insight.units_sold == 4
    assert insight.average_order_value == 60
    assert insight.previous_average_order_value == 40
    # A bought twice in the window; B once.
    assert insight.customers == 2
    assert insight.returning_customers == 1
    assert insight.new_customers == 1
    assert insight.cancelled_orders == 1
    assert insight.cancellation_rate == pytest.approx(0.25)
    assert insight.status_breakdown["delivered"] == 3
    assert insight.status_breakdown["pending"] == 1
    assert insight.status_breakdown["cancelled"] == 1
    assert insight.avg_confirm_minutes == 15
    assert insight.confirm_sample == 2
    # Nothing dispatched: no average rather than a fake zero.
    assert insight.avg_dispatch_hours is None
    assert insight.top_cities[0].city == "Accra"
    assert insight.top_cities[0].orders == 2
    assert {p.weekday for p in insight.weekday_points} == set(range(7))
    assert sum(p.sales for p in insight.weekday_points) == 180


def test_a_customer_who_bought_before_the_window_is_returning():
    sold = [
        _order(placed=TODAY - timedelta(days=60), phone="A"),
        _order(placed=TODAY, phone="A"),
    ]
    insight = build_vendor_insights(
        sold=sold, every=sold, period="7d", period_days=7, now=NOW,
        confirm_minutes=[], dispatch_hours=[],
    )
    assert insight.customers == 1
    assert insight.returning_customers == 1


def test_empty_shop_has_no_rates_to_report():
    insight = build_vendor_insights(
        sold=[], every=[], period="30d", period_days=30, now=NOW,
        confirm_minutes=[], dispatch_hours=[],
    )
    assert insight.average_order_value is None
    assert insight.cancellation_rate is None
    assert insight.avg_confirm_minutes is None
    assert insight.top_cities == []


def test_order_summary_counts_queues_overdue_and_requests():
    late = NOW - timedelta(minutes=VENDOR_ORDER_OVERDUE_MINUTES + 5)
    orders = [
        _order(placed=late, status="pending", total=10),
        _order(placed=NOW - timedelta(minutes=5), status="confirmed", total=20,
               cancellation_status="requested"),
        _order(placed=late, status="ready", total=30),
        _order(placed=late, status="delivered", total=40),
        _order(placed=late, status="cancelled", total=50),
    ]

    summary = build_order_summary(orders, now=NOW)

    assert summary.total == 5
    assert summary.queues == {"new": 2, "active": 1, "done": 2}
    assert summary.by_status["ready"] == 1
    assert summary.overdue == 2
    assert summary.cancellation_requests == 1
    assert summary.open_value == 60
    assert summary.oldest_open_at == late


def test_queue_sort_is_oldest_first_until_done():
    older = _order(placed=NOW - timedelta(hours=3), status="pending")
    newer = _order(placed=NOW - timedelta(hours=1), status="confirmed")
    done_old = _order(placed=NOW - timedelta(days=3), status="delivered")
    done_new = _order(placed=NOW - timedelta(days=1), status="delivered")
    rows = [newer, done_old, older, done_new]

    assert filter_and_sort_by_queue(rows, "new") == [older, newer]
    assert filter_and_sort_by_queue(rows, "done") == [done_new, done_old]


def _approve(db, vendor):
    from app.models.user import VendorStatus

    vendor.vendor_status = VendorStatus.APPROVED
    db.commit()


def test_orders_endpoint_filters_by_queue_and_summary_matches(db, make_user):
    from app.controllers.vendor.insights import fetch_vendor_insights, fetch_vendor_order_summary
    from app.controllers.vendor_controller import list_vendor_orders

    order, _shopper, vendor = _paid_order(db, make_user, paid_with="momo")
    _approve(db, vendor)

    assert [str(o.id) for o in list_vendor_orders(db, vendor, queue="new")] == [str(order.id)]
    assert list_vendor_orders(db, vendor, queue="active") == []
    # No queue keeps the old behaviour.
    assert [str(o.id) for o in list_vendor_orders(db, vendor)] == [str(order.id)]

    summary = fetch_vendor_order_summary(db, vendor)
    assert summary.total == 1
    assert summary.queues["new"] == 1

    insight = fetch_vendor_insights(db, vendor, period="30d")
    # Pending is owed work, not a sale yet.
    assert insight.period_orders == 0
    assert insight.status_breakdown["pending"] == 1


def test_another_vendor_gets_empty_counters(db, make_user):
    from app.controllers.vendor.insights import fetch_vendor_order_summary

    _paid_order(db, make_user, paid_with="momo")
    stranger = make_user("vendor")
    _approve(db, stranger)

    assert fetch_vendor_order_summary(db, stranger).total == 0


def test_a_shops_order_list_looks_up_payouts_once(db, make_user):
    from sqlalchemy import event
    from test_wallet_paid_cancellations_refund_to_wallet import _paid_order

    from app.controllers.vendor_controller import list_vendor_orders
    from app.models import OrderItem, OrderPackage, VendorWallet, VendorWalletTransaction

    first, shopper, vendor = _paid_order(db, make_user, paid_with="momo")
    _approve(db, vendor)
    second, _, other = _paid_order(db, make_user, paid_with="momo")
    for model in (OrderItem, OrderPackage):
        db.query(model).filter_by(order_id=second.id, vendor_user_id=other.id).update({"vendor_user_id": vendor.id})
    wallet = db.query(VendorWallet).filter_by(vendor_user_id=vendor.id).first() or VendorWallet(vendor_user_id=vendor.id)
    db.add(wallet)
    db.flush()
    db.add(VendorWalletTransaction(
        wallet_id=wallet.id, vendor_user_id=vendor.id, order_id=first.id, kind="sale_settlement",
        title="Sale", amount=10, balance_after=10,
    ))
    db.commit()

    asked = []

    def note(_conn, _cursor, statement, *_rest):
        asked.append("FROM vendor_wallet_transactions" in statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", note)
    try:
        orders = {order.id: order.is_settled for order in list_vendor_orders(db, vendor)}
    finally:
        event.remove(engine, "before_cursor_execute", note)
    assert orders == {first.id: True, second.id: False}
    assert sum(asked) == 1
