"""A per-category minimum price, so placeholder listings stop reaching shoppers.

Products priced GH₵1 are live -- "Classic Men Sleeves", "White Therapy
Gluta..." -- and they drag store cards down to "From GH₵1" and produce -99%
badges. They are placeholders a vendor never came back to finish.

The number itself is nobody's to guess. A GH₵1 sachet is a real price in
groceries and an obvious mistake in furniture, so the floor is per category and
set by ODOS, not hard-coded by whoever wrote this. Null means no floor, which is
what every category starts with: turning this on must be a decision somebody
takes per category, not a migration that silently delists live products.

Revision ID: c3d4e5category_min_price
Revises: b2c3d4suspension_reason
"""

from alembic import op
import sqlalchemy as sa

revision = "c3d4e5category_min_price"
down_revision = "b2c3d4suspension_reason"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "categories",
        sa.Column("min_price", sa.Integer(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("categories", "min_price")
