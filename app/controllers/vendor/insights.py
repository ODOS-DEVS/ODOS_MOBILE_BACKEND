"""Seller-centre insights: period comparison, fulfilment speed, order counters.

Everything here is computed from records that already exist -- order packages,
order items and the order timeline -- so there is no new table and nothing to
backfill. Figures follow the same rules as `fetch_vendor_analytics`: a sale is
a package in `VENDOR_SALES_ORDER_STATUSES`, dated by when the order was placed.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.controllers.vendor._shared import require_vendor_access
from app.models import Order, OrderPackage, OrderStatusEvent, User
from app.schemas.vendor import VendorOrderRead
from app.schemas.vendor_insights import (
    VendorCityPoint,
    VendorInsightsRead,
    VendorOrderSummaryRead,
    VendorWeekdayPoint,
)

#: Matches the web and mobile "late" badge, so the counter and the badges agree.
VENDOR_ORDER_OVERDUE_MINUTES = 45

VENDOR_ORDER_QUEUES: dict[str, set[str]] = {
    "new": {"pending", "confirmed"},
    "active": {"processing", "ready", "out_for_delivery"},
    "done": {"delivered", "cancelled", "canceled", "refunded"},
}

_STATUS_ORDER = (
    "pending",
    "confirmed",
    "processing",
    "ready",
    "out_for_delivery",
    "delivered",
    "cancelled",
)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _placed(order: VendorOrderRead) -> datetime:
    return _aware(order.placed_at or order.created_at)  # type: ignore[return-value]


def _waiting_since(order: VendorOrderRead) -> datetime:
    return _aware(order.paid_at) or _placed(order)


def _customer_key(order: VendorOrderRead) -> str:
    """The same identity `/vendor/customers` groups by: phone, else name."""
    phone = (order.customer_phone or "").strip()
    name = (order.customer_name or "").strip() or "Customer"
    return phone or f"name:{name.lower()}"


def _canonical_status(status: str) -> str:
    return "cancelled" if status in {"canceled", "refunded"} else status


def queue_of(status: str) -> str:
    for queue, statuses in VENDOR_ORDER_QUEUES.items():
        if status in statuses:
            return queue
    return "new"


def filter_and_sort_by_queue(orders: list[VendorOrderRead], queue: str) -> list[VendorOrderRead]:
    """Oldest first while something is owed to the customer; newest first once closed.

    The same order the web queue tabs have always used, now applied before
    paging so page two follows on from page one.
    """
    rows = [order for order in orders if queue_of(order.status) == queue]
    rows.sort(key=_waiting_since, reverse=queue == "done")
    return rows


def _average(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 1) if values else None


def build_vendor_insights(
    *,
    sold: list[VendorOrderRead],
    every: list[VendorOrderRead],
    period: str,
    period_days: int,
    now: datetime,
    confirm_minutes: list[float],
    dispatch_hours: list[float],
) -> VendorInsightsRead:
    """Pure aggregation, separated from the queries so it can be unit tested.

    `sold` is the vendor's working list (unpaid and cancelled-before-payment
    left out); `every` adds orders the shopper cancelled after paying, which
    the cancellation rate has to see.
    """
    from app.controllers.vendor_controller import VENDOR_SALES_ORDER_STATUSES

    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    period_start = today_start - timedelta(days=period_days - 1)
    previous_start = period_start - timedelta(days=period_days)

    def counts_as_sale(order: VendorOrderRead) -> bool:
        return order.status in VENDOR_SALES_ORDER_STATUSES

    current = [o for o in sold if counts_as_sale(o) and _placed(o) >= period_start]
    previous = [
        o for o in sold if counts_as_sale(o) and previous_start <= _placed(o) < period_start
    ]

    period_sales = round(sum(float(o.total_amount or 0) for o in current), 2)
    previous_sales = round(sum(float(o.total_amount or 0) for o in previous), 2)

    # Customers: anyone with a sale in the window. Returning means they had
    # bought from this shop before the window opened, or more than once in it.
    first_seen: dict[str, datetime] = {}
    for order in sold:
        if not counts_as_sale(order):
            continue
        key = _customer_key(order)
        placed = _placed(order)
        if key not in first_seen or placed < first_seen[key]:
            first_seen[key] = placed
    orders_in_window: dict[str, int] = defaultdict(int)
    for order in current:
        orders_in_window[_customer_key(order)] += 1
    returning = sum(
        1
        for key, count in orders_in_window.items()
        if count > 1 or first_seen.get(key, period_start) < period_start
    )

    in_window_all = [o for o in every if _placed(o) >= period_start]
    breakdown = dict.fromkeys(_STATUS_ORDER, 0)
    for order in in_window_all:
        status = _canonical_status(order.status)
        breakdown[status] = breakdown.get(status, 0) + 1
    cancelled = breakdown.get("cancelled", 0)
    decided = len(current) + cancelled

    weekday: dict[int, dict[str, float]] = {d: {"sales": 0.0, "orders": 0} for d in range(7)}
    cities: dict[str, dict[str, float]] = {}
    for order in current:
        bucket = weekday[_placed(order).weekday()]
        bucket["sales"] += float(order.total_amount or 0)
        bucket["orders"] += 1
        city = (order.address_city or "").strip()
        if city:
            label = city.title()
            entry = cities.setdefault(label, {"sales": 0.0, "orders": 0})
            entry["sales"] += float(order.total_amount or 0)
            entry["orders"] += 1

    top_cities = sorted(cities.items(), key=lambda item: (-item[1]["orders"], -item[1]["sales"]))[:5]

    return VendorInsightsRead(
        period=period,
        period_days=period_days,
        period_sales=period_sales,
        period_orders=len(current),
        previous_period_sales=previous_sales,
        previous_period_orders=len(previous),
        units_sold=sum(sum(item.quantity for item in o.items) for o in current),
        average_order_value=round(period_sales / len(current), 2) if current else None,
        previous_average_order_value=round(previous_sales / len(previous), 2) if previous else None,
        customers=len(orders_in_window),
        returning_customers=returning,
        new_customers=len(orders_in_window) - returning,
        cancelled_orders=cancelled,
        cancellation_rate=round(cancelled / decided, 4) if decided else None,
        status_breakdown=breakdown,
        avg_confirm_minutes=_average(confirm_minutes),
        confirm_sample=len(confirm_minutes),
        avg_dispatch_hours=_average(dispatch_hours),
        dispatch_sample=len(dispatch_hours),
        weekday_points=[
            VendorWeekdayPoint(weekday=d, sales=round(v["sales"], 2), orders=int(v["orders"]))
            for d, v in weekday.items()
        ],
        top_cities=[
            VendorCityPoint(city=name, sales=round(v["sales"], 2), orders=int(v["orders"]))
            for name, v in top_cities
        ],
    )


def _fulfilment_timings(
    db: Session, user: User, period_start: datetime
) -> tuple[list[float], list[float]]:
    """Minutes from payment to this vendor confirming; hours to dispatch.

    Confirmation is the vendor's own `confirmed` event on the timeline (the
    actor is recorded), so another shop on a shared order never counts.
    Dispatch is the package's own `dispatched_at`.
    """
    order_start = func.coalesce(Order.paid_at, Order.placed_at, Order.created_at)

    confirmed_rows = db.execute(
        select(order_start.label("start"), func.min(OrderStatusEvent.occurred_at).label("at"))
        .join(Order, OrderStatusEvent.order_id == Order.id)
        .where(
            OrderStatusEvent.status == "confirmed",
            OrderStatusEvent.actor_id == user.id,
            func.coalesce(Order.placed_at, Order.created_at) >= period_start,
        )
        .group_by(Order.id, order_start)
    ).all()
    confirm_minutes = [
        max(0.0, (_aware(row.at) - _aware(row.start)).total_seconds() / 60)
        for row in confirmed_rows
        if row.at and row.start
    ]

    dispatched_rows = db.execute(
        select(order_start.label("start"), OrderPackage.dispatched_at.label("at"))
        .join(Order, OrderPackage.order_id == Order.id)
        .where(
            OrderPackage.vendor_user_id == user.id,
            OrderPackage.dispatched_at.is_not(None),
            func.coalesce(Order.placed_at, Order.created_at) >= period_start,
        )
    ).all()
    dispatch_hours = [
        max(0.0, (_aware(row.at) - _aware(row.start)).total_seconds() / 3600)
        for row in dispatched_rows
        if row.at and row.start
    ]
    return confirm_minutes, dispatch_hours


def fetch_vendor_insights(db: Session, user: User, *, period: str | None = None) -> VendorInsightsRead:
    from app.controllers.vendor_controller import (
        _parse_analytics_period,
        list_vendor_orders_payloads,
    )

    require_vendor_access(user)
    normalized, days = _parse_analytics_period(period)
    now = datetime.now(UTC)
    period_start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)

    every = list_vendor_orders_payloads(db, user, include_paid_cancelled=True)
    sold = [o for o in every if _canonical_status(o.status) != "cancelled"]
    confirm_minutes, dispatch_hours = _fulfilment_timings(db, user, period_start)

    return build_vendor_insights(
        sold=sold,
        every=every,
        period=normalized,
        period_days=days,
        now=now,
        confirm_minutes=confirm_minutes,
        dispatch_hours=dispatch_hours,
    )


def build_order_summary(orders: list[VendorOrderRead], *, now: datetime) -> VendorOrderSummaryRead:
    by_status = dict.fromkeys(_STATUS_ORDER, 0)
    queues = dict.fromkeys(VENDOR_ORDER_QUEUES, 0)
    overdue = 0
    requests = 0
    open_value = 0.0
    oldest_open: datetime | None = None
    threshold = timedelta(minutes=VENDOR_ORDER_OVERDUE_MINUTES)

    for order in orders:
        status = _canonical_status(order.status)
        by_status[status] = by_status.get(status, 0) + 1
        queue = queue_of(order.status)
        queues[queue] += 1
        if order.cancellation_status == "requested":
            requests += 1
        if queue == "done":
            continue
        open_value += float(order.total_amount or 0)
        since = _waiting_since(order)
        if now - since >= threshold:
            overdue += 1
        if oldest_open is None or since < oldest_open:
            oldest_open = since

    return VendorOrderSummaryRead(
        total=len(orders),
        by_status=by_status,
        queues=queues,
        overdue=overdue,
        overdue_minutes=VENDOR_ORDER_OVERDUE_MINUTES,
        cancellation_requests=requests,
        open_value=round(open_value, 2),
        oldest_open_at=oldest_open,
    )


def fetch_vendor_order_summary(db: Session, user: User) -> VendorOrderSummaryRead:
    """Counters over the same set of orders the Orders page lists."""
    from app.controllers.vendor_controller import list_vendor_orders_payloads

    require_vendor_access(user)
    orders = list_vendor_orders_payloads(db, user, include_paid_cancelled=True)
    return build_order_summary(orders, now=datetime.now(UTC))
