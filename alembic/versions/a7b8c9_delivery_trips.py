"""One rider, several stops: trips, day runs, distance prices.

Revision ID: a7b8c9trips
Revises: f6a7b8relist

Additive, apart from one index: a live delivery is now unique per order *and
shop* rather than per order, because an order from three shops has three.
Every existing row already satisfies the wider rule.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a7b8c9trips"
down_revision = "f6a7b8relist"
branch_labels = None
depends_on = None

UUID = postgresql.UUID(as_uuid=True)
NOW = sa.func.now()
LIVE = "status NOT IN ('delivered', 'returned', 'cancelled', 'disputed')"
EMPTY = sa.text("'[]'::jsonb")


def _time(name: str) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def _created() -> sa.Column:
    return sa.Column("created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False)


def _money(name: str, default: str) -> sa.Column:
    return sa.Column(name, sa.Numeric(10, 2), nullable=False, server_default=default)


def _flag(name: str, default: str) -> sa.Column:
    return sa.Column(name, sa.Boolean(), nullable=False, server_default=default)


def _count(name: str, default: str = "0") -> sa.Column:
    return sa.Column(name, sa.Integer(), nullable=False, server_default=default)


def _ref(name: str, target: str, ondelete: str, nullable: bool = True) -> sa.Column:
    return sa.Column(name, UUID, sa.ForeignKey(target, ondelete=ondelete), nullable=nullable)


ADDED = {
    "deliveries": lambda: [
        _ref("trip_id", "delivery_trips.id", "SET NULL"),
        _count("pickup_stop"),
        _count("dropoff_stop"),
        sa.Column("service", sa.String(8), nullable=False, server_default="fast"),
        sa.Column("deliver_on", sa.Date(), nullable=True),
        sa.Column("pickup_distance_m", sa.Integer(), nullable=True),
        sa.Column("shop_rating", sa.Integer(), nullable=True),
        sa.Column("shop_rating_tags", postgresql.JSONB(), nullable=True),
        sa.Column("place_note", sa.String(200), nullable=True),
    ],
    "delivery_offers": lambda: [
        sa.Column("missed_courier_ids", postgresql.JSONB(), nullable=False, server_default=EMPTY)
    ],
    "delivery_zones": lambda: [
        _money("extra_shop_pay", "3"),
        _flag("day_runs_enabled", "true"),
        _money("day_start_pay", "20"),
        _money("day_per_order", "5"),
        _money("day_min_pay", "70"),
        _count("day_min_orders", "4"),
        _flag("fast_paused", "false"),
        sa.Column("pause_reason", sa.String(160), nullable=True),
    ],
    "delivery_settings": lambda: [
        _flag("distance_pricing", "true"),
        sa.Column("distance_bands", postgresql.JSONB(), nullable=True),
        sa.Column("extra_shop_fee", sa.Float(), nullable=False, server_default="6"),
        _count("day_cutoff_hour", "12"),
        _flag("odos_free_delivery", "false"),
        _flag("collect_enabled", "true"),
    ],
    "couriers": lambda: [
        _count("missed_offers"),
        _flag("auto_cashout", "false"),
        sa.Column("heading_latitude", sa.Float(), nullable=True),
        sa.Column("heading_longitude", sa.Float(), nullable=True),
        _time("heading_until"),
    ],
    "order_packages": lambda: [
        sa.Column("trip_group", sa.Integer(), nullable=True),
        _time("ready_by"),
        _time("ready_at"),
        _time("late_reminded_at"),
        sa.Column("handover_code_cipher", sa.String(255), nullable=True),
        _count("handover_failed_attempts"),
    ],
    "orders": lambda: [
        sa.Column("receiver_name", sa.String(120), nullable=True),
        sa.Column("deliver_on", sa.Date(), nullable=True),
    ],
    "products": lambda: [sa.Column("package_size", sa.String(8), nullable=False, server_default="small")],
}


def upgrade() -> None:
    op.create_table(
        "delivery_trips",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="waiting", index=True),
        sa.Column("order_id", UUID, sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=True, index=True),
        sa.Column("courier_id", UUID, sa.ForeignKey("couriers.id", ondelete="SET NULL"), nullable=True, index=True),
        sa.Column("zone_id", UUID, sa.ForeignKey("delivery_zones.id", ondelete="SET NULL"), nullable=True, index=True),
        sa.Column("run_date", sa.Date(), nullable=True),
        _time("respond_by"),
        sa.Column("declined_courier_ids", postgresql.JSONB(), nullable=False, server_default=EMPTY),
        sa.Column("distance_km", sa.Numeric(7, 2), nullable=True),
        sa.Column("rider_pay_amount", sa.Numeric(10, 2), nullable=True),
        sa.Column("rider_pay_breakdown", postgresql.JSONB(), nullable=True),
        _time("accepted_at"),
        _time("finished_at"),
        _created(),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False),
        sa.CheckConstraint("kind IN ('combined', 'day')", name="ck_delivery_trips_kind"),
    )
    op.create_table(
        "delivery_day_bookings",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("courier_id", UUID, sa.ForeignKey("couriers.id", ondelete="CASCADE"), nullable=False, index=True),
        _ref("zone_id", "delivery_zones.id", "CASCADE", nullable=False),
        sa.Column("run_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False, server_default="booked"),
        _ref("trip_id", "delivery_trips.id", "SET NULL"),
        _created(),
    )
    op.create_index("ix_day_bookings_zone_day", "delivery_day_bookings", ["zone_id", "run_date"])
    op.create_index(
        "uq_day_bookings_one_per_day", "delivery_day_bookings", ["courier_id", "run_date"], unique=True,
        postgresql_where=sa.text("status <> 'cancelled'"),
    )
    op.create_table(
        "rider_alerts",
        sa.Column("id", UUID, primary_key=True),
        sa.Column("courier_id", UUID, sa.ForeignKey("couriers.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("kind", sa.String(12), nullable=False),
        _ref("delivery_id", "deliveries.id", "SET NULL"),
        sa.Column("note", sa.String(300), nullable=True),
        sa.Column("latitude", sa.Float(), nullable=True),
        sa.Column("longitude", sa.Float(), nullable=True),
        sa.Column(
            "rescue_courier_id", UUID, sa.ForeignKey("couriers.id", ondelete="SET NULL"), nullable=True, index=True
        ),
        sa.Column("code_cipher", sa.String(255), nullable=True),
        _count("code_failed_attempts"),
        sa.Column("status", sa.String(10), nullable=False, server_default="open", index=True),
        _ref("closed_by_user_id", "users.id", "SET NULL"),
        _time("closed_at"),
        _created(),
    )
    for table, columns in ADDED.items():
        for column in columns():
            op.add_column(table, column)
    op.create_index("ix_deliveries_trip_id", "deliveries", ["trip_id"])
    op.create_index("ix_deliveries_deliver_on", "deliveries", ["deliver_on"])
    op.create_check_constraint(
        "ck_products_package_size", "products", "package_size IN ('small', 'medium', 'large')"
    )
    op.drop_index("uq_deliveries_active_order", table_name="deliveries")
    op.create_index(
        "uq_deliveries_active_order_shop", "deliveries", ["order_id", sa.text("coalesce(vendor_id, '')")],
        unique=True, postgresql_where=sa.text(LIVE),
    )


def downgrade() -> None:
    # Fails, on purpose, while an order still has two live deliveries.
    op.create_index(
        "uq_deliveries_active_order", "deliveries", ["order_id"], unique=True, postgresql_where=sa.text(LIVE)
    )
    op.drop_index("uq_deliveries_active_order_shop", table_name="deliveries")
    op.drop_constraint("ck_products_package_size", "products", type_="check")
    op.drop_index("ix_deliveries_deliver_on", table_name="deliveries")
    op.drop_index("ix_deliveries_trip_id", table_name="deliveries")
    for table, columns in reversed(ADDED.items()):
        for column in reversed(columns()):
            op.drop_column(table, column.name)
    op.drop_table("rider_alerts")
    op.drop_table("delivery_day_bookings")
    op.drop_table("delivery_trips")
