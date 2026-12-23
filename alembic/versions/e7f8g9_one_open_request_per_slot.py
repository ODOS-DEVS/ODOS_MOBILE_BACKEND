"""One open booking request per customer, per service, per start time.

`ix_bookings_no_overlap` holds a slot only once a booking is real -- it covers
`pending_payment`, `confirmed` and `in_progress`. That is deliberate: an
unaccepted request reserves nothing, so two *different* customers may both ask
for the same time and the provider chooses between them.

It says nothing, though, about one customer asking repeatedly. Eight identical
POSTs to `/api/services/{id}/bookings` for the same 14:00 slot were all
answered 201, and each one sent the provider its own "new booking request"
push. A `pending_provider` request costs the sender nothing -- no payment is
taken until the provider accepts -- so nothing capped it, and a provider's
request queue and notification stream could be filled by a single account at
will.

This index makes the duplicate impossible rather than merely discouraged. The
application pre-checks too, so the usual answer is a sentence instead of a
constraint error, but that check cannot be atomic with the insert: the eight
requests above were concurrent and every one of them passed it.

Scoped to `pending_provider` alone. Accepting a request moves the row to
`pending_payment`, out of this index, so a provider accepting one request can
never collide with another the same customer still has open. Declined,
cancelled and expired rows leave the index too, which lets a customer ask
again after a refusal -- the thing they would reasonably want to do.

Revision ID: e7f8g9onerequest
Revises: d6e7f8quote_duration_repair
"""

from sqlalchemy import text

from alembic import op

revision = "e7f8g9onerequest"
down_revision = "d6e7f8quote_duration_repair"
branch_labels = None
depends_on = None

INDEX_NAME = "uq_bookings_one_open_request"

#: Rows that would violate the index on the way in. Creating a unique index
#: over existing duplicates fails with a bare "could not create unique index",
#: which names the index but not the bookings -- so this reports them instead.
FIND_DUPLICATES = """
    SELECT service_id,
           customer_user_id,
           scheduled_start_at,
           count(*) AS copies
      FROM bookings
     WHERE scheduled_start_at IS NOT NULL
       AND status = 'pending_provider'
     GROUP BY service_id, customer_user_id, scheduled_start_at
    HAVING count(*) > 1
     ORDER BY copies DESC
     LIMIT 20
"""


def upgrade() -> None:
    duplicates = op.get_bind().execute(text(FIND_DUPLICATES)).all()
    if duplicates:
        listed = "\n".join(
            f"    service={row.service_id} customer={row.customer_user_id} "
            f"start={row.scheduled_start_at} copies={row.copies}"
            for row in duplicates
        )
        raise RuntimeError(
            "Cannot add "
            + INDEX_NAME
            + ": there are already duplicate open requests.\n\n"
            + listed
            + "\n\nEach group is one customer asking for one time more than once. "
            "Deciding which to keep is a judgement about someone's booking, not "
            "something a migration should make silently. Keep the earliest of "
            "each group and move the rest to 'declined' or 'expired', then run "
            "this again."
        )

    op.create_index(
        INDEX_NAME,
        "bookings",
        ["service_id", "customer_user_id", "scheduled_start_at"],
        unique=True,
        postgresql_where="scheduled_start_at IS NOT NULL AND status = 'pending_provider'",
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="bookings")
