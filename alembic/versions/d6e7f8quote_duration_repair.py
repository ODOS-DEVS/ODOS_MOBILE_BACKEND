"""Correct quotes stored in calendar days when they meant working days.

The quote form collected a number and a unit and multiplied before sending.
`formatDuration` has always treated a day as 480 minutes -- a working day,
which is what a trade quoting "five days" means -- and the form multiplied by
1440. So five days was stored as 7200 minutes and read back to the provider
who typed it, and the customer waiting on it, as "About 15 days". QTE-712723
on staging is one of these.

The form is fixed. This repairs what it already wrote.

Only durations that are an exact multiple of 1440 *and larger than it* are
touched. The old chips topped out at 960, and a value like 480 or 2400 is
already right, so neither is disturbed.

1440 itself is deliberately left alone, and is the one case a human should
look at. It is ambiguous: the broken control produced it from "1 day", and
the working hours input produces it from "24 hours" -- which is three working
days and perfectly correct. Nothing in the row distinguishes them, so
rewriting it would be a guess that silently halves somebody's quoted
duration. Any quote sitting at 1440 is worth checking by hand.

Deliberately conservative. A quote is a price somebody agreed to, and the
duration is part of what was agreed: rewriting one that was always right is
worse than leaving one that was always wrong, because the first is invisible
and the second is at least reported.

Revision ID: d6e7f8quote_duration_repair
Revises: c5d6e7unpaid_confirmed_bookings
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "d6e7f8quote_duration_repair"
down_revision = "c5d6e7unpaid_confirmed_bookings"
branch_labels = None
depends_on = None

#: What the form should have multiplied by, and what it did.
WORKING_DAY = 480
CALENDAR_DAY = 1440

#: Only values the broken control could have produced unambiguously: an exact
#: number of calendar days, and more than one of them. 1440 is excluded
#: because the working hours input reaches it too -- see the note above.
_AFFECTED = f"""
    WHERE estimated_duration_minutes IS NOT NULL
      AND estimated_duration_minutes % {CALENDAR_DAY} = 0
      AND estimated_duration_minutes > {CALENDAR_DAY}
"""


def upgrade() -> None:
    connection = op.get_bind()

    # Divide out the wrong unit and apply the right one: 7200 -> 5 -> 2400.
    connection.execute(
        sa.text(
            f"""
            UPDATE service_quotations
            SET estimated_duration_minutes =
                    (estimated_duration_minutes / {CALENDAR_DAY}) * {WORKING_DAY},
                updated_at = now()
            {_AFFECTED}
            """
        )
    )

    # Bookings raised from those quotes carry the same figure in their
    # schedule. Only the ones still ahead of us: a booking that has already
    # happened should keep the record of what was agreed at the time.
    connection.execute(
        sa.text(
            """
            UPDATE bookings b
            SET scheduled_end_at =
                    b.scheduled_start_at
                    + make_interval(mins => (q.estimated_duration_minutes)::int),
                updated_at = now()
            FROM service_quotations q
            WHERE q.booking_id = b.id
              AND b.scheduled_start_at IS NOT NULL
              AND b.scheduled_end_at IS NOT NULL
              AND b.scheduled_start_at > now()
              AND q.estimated_duration_minutes IS NOT NULL
            """
        )
    )


def downgrade() -> None:
    """Deliberately does nothing.

    Putting the inflated figures back would restore quotes that read as three
    times the work they are. A repair has no meaningful inverse.
    """
