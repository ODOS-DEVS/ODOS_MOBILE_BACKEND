"""Finding riders in rounds, and what the delivery flow needs to resist abuse.

Revision ID: c3d4e5findingriders
Revises: b2c3d4livetracking

Additive, apart from one widened check.

* delivery_offers  invited_courier_ids (null = everyone in scope), round, and
                   requested_by: 'auto', or 'shop' when it asked for one rider.
* deliveries       arrival_distance_m, how far from the customer's pin the phone
                   was when the rider said they had arrived; failed_trip_review,
                   null | 'pending' | 'paid' | 'refused'; late_pickup_warned_at.
* orders           address_latitude/longitude, the pin as it was at checkout, so
                   moving a saved address later can't change a rider's pay; and
                   hidden_at, set when the shopper removes a cancelled order from
                   their list. The row, its refunds and its proof stay.
* vendor_rider_invites  status may be 'declined': the rider said no.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c3d4e5findingriders"
down_revision = "b2c3d4livetracking"
branch_labels = None
depends_on = None


INVITE_CHECK = "ck_vendor_rider_invites_status"


def upgrade() -> None:
    op.drop_constraint(INVITE_CHECK, "vendor_rider_invites", type_="check")
    op.create_check_constraint(
        INVITE_CHECK,
        "vendor_rider_invites",
        "status IN ('pending', 'accepted', 'revoked', 'declined')",
    )
    op.add_column("delivery_offers", sa.Column("invited_courier_ids", postgresql.JSONB(), nullable=True))
    op.add_column("delivery_offers", sa.Column("round", sa.Integer(), nullable=False, server_default="0"))
    op.add_column(
        "delivery_offers", sa.Column("requested_by", sa.String(10), nullable=False, server_default="auto")
    )
    op.add_column("deliveries", sa.Column("arrival_distance_m", sa.Integer(), nullable=True))
    op.add_column("deliveries", sa.Column("failed_trip_review", sa.String(10), nullable=True))
    op.add_column(
        "deliveries", sa.Column("late_pickup_warned_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("orders", sa.Column("address_latitude", sa.Float(), nullable=True))
    op.add_column("orders", sa.Column("address_longitude", sa.Float(), nullable=True))
    op.add_column("orders", sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.execute("UPDATE vendor_rider_invites SET status = 'revoked' WHERE status = 'declined'")
    op.drop_constraint(INVITE_CHECK, "vendor_rider_invites", type_="check")
    op.create_check_constraint(
        INVITE_CHECK, "vendor_rider_invites", "status IN ('pending', 'accepted', 'revoked')"
    )
    for column in ("hidden_at", "address_longitude", "address_latitude"):
        op.drop_column("orders", column)
    for column in ("late_pickup_warned_at", "failed_trip_review", "arrival_distance_m"):
        op.drop_column("deliveries", column)
    for column in ("requested_by", "round", "invited_courier_ids"):
        op.drop_column("delivery_offers", column)
