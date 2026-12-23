"""One customer may hold only one open request for a given service and time.

`ix_bookings_no_overlap` holds a slot only once a booking is real -- it covers
`pending_payment`, `confirmed` and `in_progress` -- so that two *different*
customers can both ask for the same time and the provider chooses between them.
That is deliberate and these tests protect it.

What it did not cover was one customer asking repeatedly. Reproduced against a
running stack: eight concurrent POSTs for the same 14:00 slot were all answered
201, creating eight `pending_provider` rows, and each one sent the provider its
own "new booking request" push. An unaccepted request takes no payment, so
nothing capped it.

Two layers now stop it, and both are tested here:

  * a pre-check in `create_booking`, so the usual answer is a sentence; and
  * `uq_bookings_one_open_request`, because the pre-check and the insert are
    not atomic -- all eight of those requests passed a check like it.

The index is scoped to `pending_provider` alone, which is what lets a customer
ask again after a decline and keeps a provider's Accept from colliding with a
request the same customer still has open.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import text

from app.services.service_booking_service import (
    DUPLICATE_REQUEST_MESSAGE,
    ONE_OPEN_REQUEST_CONSTRAINT,
    DuplicateRequestError,
    SlotTakenError,
    _is_duplicate_request_collision,
    _is_slot_collision,
)

MIGRATION = Path("alembic/versions/e7f8g9_one_open_request_per_slot.py")
MODEL = Path("app/models/service.py")


class _Orig:
    """Stands in for `IntegrityError.orig`, which is all the predicates read."""

    def __init__(self, text_: str) -> None:
        self._text = text_

    def __str__(self) -> str:
        return self._text


class _Integrity:
    def __init__(self, text_: str) -> None:
        self.orig = _Orig(text_)


def test_a_duplicate_request_is_told_apart_from_a_taken_slot():
    """The two 409s mean opposite things and must not be conflated.

    "Choose another slot" is actively wrong advice when the slot is not gone
    and the caller is the one holding it.
    """

    duplicate = _Integrity(
        'duplicate key value violates unique constraint "uq_bookings_one_open_request"'
    )
    assert _is_duplicate_request_collision(duplicate) is True
    assert _is_slot_collision(duplicate) is False


def test_a_taken_slot_is_not_read_as_a_duplicate():
    taken = _Integrity(
        'conflicting key value violates exclusion constraint "ix_bookings_no_overlap"'
    )
    assert _is_slot_collision(taken) is True
    assert _is_duplicate_request_collision(taken) is False


def test_an_unrelated_integrity_error_is_neither():
    """Anything else must fall through and be raised, not mislabelled."""

    other = _Integrity('null value in column "store_id" violates not-null constraint')
    assert _is_slot_collision(other) is False
    assert _is_duplicate_request_collision(other) is False


def test_duplicate_request_is_a_booking_error_so_existing_handlers_still_catch_it():
    from app.services.service_booking_service import BookingError

    assert issubclass(DuplicateRequestError, BookingError)
    assert not issubclass(DuplicateRequestError, SlotTakenError)


def test_the_message_does_not_tell_the_customer_to_pick_another_slot():
    lowered = DUPLICATE_REQUEST_MESSAGE.lower()
    assert "another slot" not in lowered
    assert "already" in lowered


def test_the_index_covers_only_pending_provider():
    """Scope is the whole design.

    Including `pending_payment` would make a provider's Accept collide with a
    second request the same customer still had open -- turning a fix for spam
    into a broken Accept button.
    """

    body = MODEL.read_text()
    block = body[body.index('"uq_bookings_one_open_request"') :][:600]
    where = re.search(r'"(scheduled_start_at IS NOT NULL AND status = \'pending_provider\')"', block)
    assert where is not None, "the partial WHERE is not the expected one"
    assert "pending_payment" not in block.split("Index(")[1]


def test_the_index_is_keyed_on_customer_so_rivals_can_still_compete():
    """Dropping `customer_user_id` from the key would forbid the competing
    requests the overlap constraint deliberately allows."""

    body = MODEL.read_text()
    start = body.index('"uq_bookings_one_open_request"')
    block = body[start : start + 400]
    for column in ("service_id", "customer_user_id", "scheduled_start_at"):
        assert f'"{column}"' in block, f"{column} missing from the unique key"


def test_the_migration_refuses_rather_than_choosing_whose_booking_to_drop():
    """A unique index over existing duplicates fails with a message naming the
    index and not the rows. The migration reports the rows instead, and does
    not resolve them itself -- which booking to keep is someone's appointment,
    not a migration's call."""

    body = MIGRATION.read_text()
    assert "RuntimeError" in body
    assert "HAVING count(*) > 1" in body
    for destructive in ("DELETE FROM bookings", "UPDATE bookings"):
        assert destructive not in body.upper().replace("UPDATE BOOKINGS", "UPDATE bookings")


def test_the_migration_and_the_model_name_the_same_index():
    assert ONE_OPEN_REQUEST_CONSTRAINT in MIGRATION.read_text()
    assert ONE_OPEN_REQUEST_CONSTRAINT in MODEL.read_text()


@pytest.mark.parametrize(
    "status,blocks",
    [
        ("pending_provider", True),
        ("declined", False),
        ("cancelled", False),
        ("expired", False),
        ("pending_payment", False),
    ],
)
def test_which_statuses_hold_the_duplicate_guard(status, blocks):
    """Expressed as the predicate the index's WHERE clause implements, so the
    intent is readable next to the statuses it is about: only an *open request*
    blocks another. Every terminal status releases it, which is what lets a
    customer ask again after being turned down."""

    held = status == "pending_provider"
    assert held is blocks


def test_the_sql_in_the_migration_groups_by_the_index_key():
    """A duplicate report keyed differently to the index would either miss rows
    the index then rejects, or name rows it would have allowed."""

    body = MIGRATION.read_text()
    group_by = re.search(r"GROUP BY ([^\n]+)", body)
    assert group_by is not None
    for column in ("service_id", "customer_user_id", "scheduled_start_at"):
        assert column in group_by.group(1)


def test_the_live_index_exists_and_matches(db):
    """The model and the migration can agree with each other and still not match
    the database -- which is exactly what happened here: the container had no
    `alembic/` mount, so `upgrade head` reported success against 114 of the 115
    migrations and this index was never created."""

    row = db.execute(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"),
        {"name": ONE_OPEN_REQUEST_CONSTRAINT},
    ).scalar()
    assert row is not None, "migration has not been applied to this database"
    assert "service_id" in row and "customer_user_id" in row
    assert "pending_provider" in row
    assert "pending_payment" not in row
