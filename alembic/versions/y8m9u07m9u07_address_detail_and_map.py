"""Let an address say where it actually is.

`saved_addresses` held street, city, region and a GhanaPost code. That is
not how anyone in Accra directs a rider: the useful parts are the
neighbourhood, the house number, and a landmark -- "opposite the filling
station" -- none of which had anywhere to go.

The map columns are deliberately separate from the typed ones. A geocoding
result is a confident guess, and the person who lives there knows better
than the map; keeping both means a pin can be wrong without destroying the
address a human wrote.

All nullable. Every existing address reads exactly as before.

Revision ID: y8m9u07m9u07
Revises: x7l8t96l8t96
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "y8m9u07m9u07"
down_revision = "x7l8t96l8t96"
branch_labels = None
depends_on = None

COLUMNS = [
    ("area", sa.String(length=120)),
    ("house_number", sa.String(length=40)),
    ("landmark", sa.String(length=255)),
    ("delivery_instructions", sa.String(length=500)),
    ("latitude", sa.Float()),
    ("longitude", sa.Float()),
    ("formatted_address", sa.String(length=500)),
    ("place_id", sa.String(length=160)),
]


def upgrade() -> None:
    for name, kind in COLUMNS:
        op.add_column("saved_addresses", sa.Column(name, kind, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(COLUMNS):
        op.drop_column("saved_addresses", name)
