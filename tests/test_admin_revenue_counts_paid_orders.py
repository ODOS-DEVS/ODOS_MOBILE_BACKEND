"""Admin revenue is money ODOS holds: paid orders, not unpaid or cancelled ones."""

from app.controllers.admin_controller import get_admin_dashboard
from app.controllers.admin_metrics_controller import get_kpi_metrics
from app.services.advanced_analytics_service import AdvancedAnalyticsService


def _figures(db, admin):
    kpis = get_kpi_metrics(db, admin)
    stats = get_admin_dashboard(db, admin).stats
    report = AdvancedAnalyticsService.get_revenue_metrics(db)
    return (
        kpis["today"]["revenue"],
        kpis["this_month"]["revenue"],
        stats.total_revenue,
        stats.revenue_today,
        report["total_revenue"],
        report["revenue_today"],
    )


def test_every_revenue_figure_counts_the_same_orders(db, make_user, make_order):
    admin = make_user(role="admin")
    before = _figures(db, admin)

    for total, status, payment in (
        (10.0, "processing", "paid"),
        (20.0, "delivered", "paid"),
        (400.0, "pending_payment", "pending"),
        (800.0, "payment_failed", "failed"),
        (1600.0, "cancelled", "paid"),
    ):
        order = make_order(total=total)
        order.status, order.payment_status = status, payment
    db.flush()

    grown = [round(after - was, 2) for after, was in zip(_figures(db, admin), before, strict=True)]
    assert grown == [30.0] * 6
