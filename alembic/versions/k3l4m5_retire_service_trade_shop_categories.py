"""Hide shopping categories that approval created from service trades (UX-001).

Approving a services-only vendor ran activate_business_category on its first
service trade, creating an empty product category (seen locally: Caterers,
Cleaners, Plumbers). Only rows that approval itself created are touched --
placeholder subtitle and `category-` id -- and only when the title or slug is
a service category and no product uses it. They are deactivated, not deleted,
so nothing that references them breaks and the change can be undone.

Revision ID: k3l4m5servicetrades
Revises: j2k3l4pesewas
"""

from __future__ import annotations

from alembic import op

revision = "k3l4m5servicetrades"
down_revision = "j2k3l4pesewas"
branch_labels = None
depends_on = None

_PLACEHOLDER_SUBTITLE = "Browse what our shops are listing in this category."


def upgrade() -> None:
    op.execute(
        f"""
        UPDATE categories AS c
           SET is_active = false
         WHERE c.is_active
           AND c.id LIKE 'category-%'
           AND c.subtitle = '{_PLACEHOLDER_SUBTITLE}'
           AND EXISTS (
                 SELECT 1 FROM service_categories sc
                  WHERE lower(sc.title) = lower(c.title) OR sc.slug = c.slug
               )
           AND NOT EXISTS (
                 SELECT 1 FROM products p
                  WHERE p.category = c.title OR c.slug = ANY(p.category_slugs)
               )
        """
    )


def downgrade() -> None:
    # Which rows were deactivated is not recorded; nothing to undo safely.
    pass
