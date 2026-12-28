"""Re-file shoppers' order status notifications under a shopper kind (INT-001).

Order status updates addressed to the *shopper* were stored as
`vendor_order_update`, a vendor kind, so the feed hid them from every shopper
who is not an approved vendor. New events use `order_status_update`; this
re-files the existing ones so the history appears too.

Narrow by construction: only rows of that kind that route to an order and are
addressed to that order's buyer. Rows addressed to a vendor are untouched.
Downgrade restores the old kind on exactly those rows.

Revision ID: h0i1j2statuskind
Revises: g9h0i1reservation
"""

from __future__ import annotations

from alembic import op

revision = "h0i1j2statuskind"
down_revision = "g9h0i1reservation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE notification_events AS ne
           SET kind = 'order_status_update'
          FROM orders AS o
         WHERE ne.kind = 'vendor_order_update'
           AND ne.route_type = 'order'
           AND ne.route_target_id = o.id::text
           AND ne.user_id = o.user_id
        """
    )


def downgrade() -> None:
    op.execute(
        """
        UPDATE notification_events AS ne
           SET kind = 'vendor_order_update'
          FROM orders AS o
         WHERE ne.kind = 'order_status_update'
           AND ne.route_type = 'order'
           AND ne.route_target_id = o.id::text
           AND ne.user_id = o.user_id
        """
    )
