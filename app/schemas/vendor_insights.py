"""Read models for the seller centre's richer dashboard and order counters.

Kept apart from `app/schemas/vendor.py` so the long-standing analytics payload
the mobile app reads stays exactly as it was; these are additive.
"""

from datetime import datetime

from pydantic import BaseModel


class VendorWeekdayPoint(BaseModel):
    #: 0 = Monday … 6 = Sunday, matching `datetime.weekday()`.
    weekday: int
    sales: float
    orders: int


class VendorCityPoint(BaseModel):
    city: str
    sales: float
    orders: int


class VendorInsightsRead(BaseModel):
    """How the shop did over a window, set against the window before it.

    Every figure is computed from this vendor's own packages. The timing
    averages are `None` when nothing in the window was confirmed or dispatched,
    so a client can hide them instead of printing a made-up zero.
    """

    currency: str = "GHS"
    period: str
    period_days: int

    period_sales: float
    period_orders: int
    previous_period_sales: float
    previous_period_orders: int
    units_sold: int
    average_order_value: float | None = None
    previous_average_order_value: float | None = None

    customers: int
    returning_customers: int
    new_customers: int

    cancelled_orders: int
    #: Cancelled ÷ (sold + cancelled) in the window; `None` with no orders.
    cancellation_rate: float | None = None

    #: Count of orders placed in the window by this vendor's package status.
    status_breakdown: dict[str, int]

    avg_confirm_minutes: float | None = None
    confirm_sample: int = 0
    avg_dispatch_hours: float | None = None
    dispatch_sample: int = 0

    weekday_points: list[VendorWeekdayPoint]
    top_cities: list[VendorCityPoint]


class VendorOrderSummaryRead(BaseModel):
    """Whole-history counters for the Orders page, not a page of rows."""

    total: int
    by_status: dict[str, int]
    queues: dict[str, int]
    #: Open orders that have waited longer than the overdue threshold.
    overdue: int
    overdue_minutes: int
    cancellation_requests: int
    #: Sum of this vendor's share on orders still open.
    open_value: float
    oldest_open_at: datetime | None = None
