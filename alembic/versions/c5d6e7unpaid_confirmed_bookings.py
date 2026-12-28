"""Send unpaid-but-confirmed bookings back to awaiting payment.

The vendor queue offered "Accept booking" alongside "Accept, ask for payment",
and on a service sold upfront the first one held the slot against GH₵0. The
customer was never asked to pay, the escrow stayed empty, and the provider
could go on to mark the work complete against nothing. BKG-217642 on staging
is one of these.

The route is closed -- `record_status_change` now refuses that move, and the
vendor queue no longer offers the button -- but closing it does not repair the
rows already in that state.

Each affected booking goes back to `pending_payment`, which is where it should
have gone when the provider accepted it. That is a real status in the machine
with a real next step: the customer is shown a Pay button and the booking
confirms itself when the money lands. The alternative -- cancelling them --
would throw away agreements both sides made in good faith.

Deliberately narrow. Only bookings that are *all* of:

  * `confirmed`, so nothing mid-work or already settled is touched;
  * against a service whose `payment_timing` is `upfront`, so pay-after
    services are left alone;
  * carrying a real amount, so free consultations are not disturbed; and
  * with nothing collected, so a part-paid booking is not reset.

A fresh payment deadline is set from the migration's own clock rather than
reusing the original: the first one expired long ago, and a deadline in the
past would have the expiry sweeper cancel these the moment it next ran, which
is precisely the outcome this is avoiding.

The status change is written into `booking_status_events` as `system`, so the
booking's history explains the jump rather than appearing to rewrite itself.

Revision ID: c5d6e7unpaid_confirmed_bookings
Revises: b4c5d6enquiry_budget_package
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "c5d6e7unpaid_confirmed_bookings"
down_revision = "b4c5d6enquiry_budget_package"
branch_labels = None
depends_on = None


#: Shared by the update and the audit insert so the two cannot select
#: different rows.
_AFFECTED = """
    FROM bookings b
    JOIN services s ON s.id = b.service_id
    WHERE b.status = 'confirmed'
      AND s.payment_timing = 'upfront'
      AND b.total_amount > 0
      AND COALESCE(b.amount_paid, 0) = 0
      AND b.earnings_released_at IS NULL
"""


def upgrade() -> None:
    connection = op.get_bind()

    # Record why each one moved before moving it, so the history reads in
    # order and a booking that is later disputed can be explained.
    connection.execute(
        sa.text(
            f"""
            INSERT INTO booking_status_events
                (id, booking_id, from_status, to_status, actor_role, note, created_at)
            -- `id` is generated in Python on this table, not by the column, so
            -- raw SQL has to supply one.
            SELECT gen_random_uuid(),
                   b.id,
                   'confirmed',
                   'pending_payment',
                   'system',
                   'Returned to awaiting payment: confirmed without payment on an '
                   'upfront service. See migration c5d6e7unpaid_confirmed_bookings.',
                   now()
            {_AFFECTED}
            """
        )
    )

    connection.execute(
        sa.text(
            f"""
            UPDATE bookings b
            SET status = 'pending_payment',
                confirmed_at = NULL,
                payment_deadline_at = now() + interval '48 hours',
                updated_at = now()
            WHERE b.id IN (SELECT b.id {_AFFECTED})
            """
        )
    )


def downgrade() -> None:
    """Deliberately does nothing.

    Putting these back to `confirmed` would restore unpaid bookings holding
    slots against an empty escrow, which is the bug. The forward migration is
    a repair, and a repair has no meaningful inverse: rolling the schema back
    does not make the money reappear.
    """
