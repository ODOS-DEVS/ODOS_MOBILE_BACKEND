"""An order carries everything that finds the door, not only the street.

Revision ID: a4b5c6wholeaddress
Revises: f2a3b4worksalone

A saved address holds a landmark, a house number, an area and a GhanaPost code,
and none of it reached the shop or the rider.
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "a4b5c6wholeaddress"
down_revision = "f2a3b4worksalone"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("address_landmark", sa.String(255), nullable=True))
    op.add_column("orders", sa.Column("address_house_number", sa.String(40), nullable=True))
    op.add_column("orders", sa.Column("address_area", sa.String(120), nullable=True))
    op.add_column("orders", sa.Column("address_gps_code", sa.String(32), nullable=True))
    op.alter_column("deliveries", "dropoff_address", type_=sa.String(1000), existing_type=sa.String(320))


def downgrade() -> None:
    op.alter_column(
        "deliveries", "dropoff_address", type_=sa.String(320), existing_type=sa.String(1000),
        postgresql_using="left(dropoff_address, 320)",
    )
    for column in ("address_gps_code", "address_area", "address_house_number", "address_landmark"):
        op.drop_column("orders", column)
