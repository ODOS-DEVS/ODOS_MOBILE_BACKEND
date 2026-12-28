"""Live tracking: the rider's heading, speed and accuracy, and a once-only
"rider nearby" marker.

Revision ID: b2c3d4livetracking
Revises: a1b2c3deliverystage2

Additive and nullable:

* couriers     current_heading (degrees from north), current_speed (m/s) and
               location_accuracy (metres), as the phone reported them with the
               current position. Still the current position only, no history.
* deliveries   nearby_notified_at, set by the ping that told the shopper their
               rider is close, so they are told once per delivery.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "b2c3d4livetracking"
down_revision = "a1b2c3deliverystage2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("couriers", sa.Column("current_heading", sa.Float(), nullable=True))
    op.add_column("couriers", sa.Column("current_speed", sa.Float(), nullable=True))
    op.add_column("couriers", sa.Column("location_accuracy", sa.Float(), nullable=True))
    op.add_column(
        "deliveries", sa.Column("nearby_notified_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("deliveries", "nearby_notified_at")
    op.drop_column("couriers", "location_accuracy")
    op.drop_column("couriers", "current_speed")
    op.drop_column("couriers", "current_heading")
