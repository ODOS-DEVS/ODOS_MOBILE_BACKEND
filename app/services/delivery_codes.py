"""Handover codes: the pickup code the vendor holds and the drop-off code the
shopper holds. The rider types each one; nothing a rider can read ever carries
either.

Storage: a code has to be shown back to its holder (the shop on its order page,
the shopper on theirs), so a one-way hash is not an option. Each code is kept
as a Fernet token keyed from the app secret, in a column no rider-facing
serializer reads. A database read alone -- a backup, a support query, a
`model_validate(from_attributes=True)` added carelessly later -- yields a token,
not a code. If the secret rotates the token stops decrypting; the code then
reads as "needs a reset" and an admin regenerates it.

Comparison is constant-time. Five wrong tries lock the code; a locked code
cannot be verified until an admin resets it (which issues a new one).

Nothing in this module logs a code.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import UTC, datetime

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Delivery, DeliveryAttempt, DeliveryEvent, DeliveryStatus

S = DeliveryStatus

CODE_LENGTH = 4
MAX_CODE_ATTEMPTS = 5

PICKUP = "pickup"
DROPOFF = "dropoff"

#: The vendor sees the pickup code from the moment a rider holds the delivery
#: until it has been collected.
PICKUP_CODE_VISIBLE = frozenset(
    {
        S.ACCEPTED.value,
        S.EN_ROUTE_TO_PICKUP.value,
        S.ARRIVED_AT_PICKUP.value,
        S.PICKUP_VERIFICATION.value,
    }
)
#: The shopper sees the drop-off code from pickup until it is handed over.
DROPOFF_CODE_VISIBLE = frozenset(
    {
        S.PICKED_UP.value,
        S.EN_ROUTE_TO_CUSTOMER.value,
        S.ARRIVED_AT_CUSTOMER.value,
        S.DELIVERY_VERIFICATION.value,
    }
)
#: Where a rider may type each code. Earlier steps are walked through
#: server-side on a match, so a rider who skipped "I've arrived" isn't stuck.
PICKUP_VERIFIABLE = PICKUP_CODE_VISIBLE
DROPOFF_VERIFIABLE = DROPOFF_CODE_VISIBLE


def _fernet() -> Fernet:
    digest = hashlib.sha256(
        b"odos-delivery-handover-codes|" + (settings.secret_key or "").encode("utf-8")
    ).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def new_code() -> str:
    return f"{secrets.randbelow(10**CODE_LENGTH):0{CODE_LENGTH}d}"


def seal(code: str) -> str:
    return _fernet().encrypt(code.encode("ascii")).decode("ascii")


def unseal(cipher: str | None) -> str | None:
    if not cipher:
        return None
    try:
        return _fernet().decrypt(cipher.encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError):
        return None


def codes_match(expected: str | None, supplied: str | None) -> bool:
    """Constant-time. A missing expected code never matches."""
    if not expected or supplied is None:
        return False
    cleaned = "".join(ch for ch in str(supplied) if not ch.isspace())
    # The length of a code is public (always CODE_LENGTH); compare_digest only
    # leaks that, never how many leading digits were right.
    return secrets.compare_digest(
        expected.encode("ascii", "ignore"), cleaned.encode("ascii", "ignore")
    )


def dropoff_failures(db: Session, delivery: Delivery) -> int:
    """Wrong drop-off codes typed on this delivery since support last reset it."""
    return int(
        db.scalar(
            select(func.coalesce(func.sum(DeliveryAttempt.code_failed_attempts), 0)).where(
                DeliveryAttempt.delivery_id.in_(_same_code(delivery))
            )
        )
        or 0
    )


def _same_code(delivery: Delivery):
    """Packages handed over together share one code, so also its five tries."""
    if delivery.trip_id is None:
        return select(Delivery.id).where(Delivery.id == delivery.id)
    return select(Delivery.id).where(
        Delivery.trip_id == delivery.trip_id, Delivery.order_id == delivery.order_id
    )


def attempts_left(failed: int | None) -> int:
    return max(MAX_CODE_ATTEMPTS - int(failed or 0), 0)


# --------------------------------------------------------------------------
# Pickup
# --------------------------------------------------------------------------


def issue_pickup_code(delivery: Delivery, code: str | None = None) -> None:
    """A fresh code each time a rider takes the delivery (claim or assign).
    A shop with several packages on one run is given the same `code` for all."""
    delivery.pickup_code_cipher = seal(code or new_code())
    delivery.pickup_code_failed_attempts = 0
    delivery.pickup_code_locked_at = None


def pickup_code_for_holder(delivery: Delivery) -> str | None:
    """The code as the vendor should see it, or None outside its window."""
    if delivery.status not in PICKUP_CODE_VISIBLE or delivery.pickup_code_locked_at:
        return None
    return unseal(delivery.pickup_code_cipher)


# --------------------------------------------------------------------------
# Drop-off (per attempt)
# --------------------------------------------------------------------------


def current_attempt(db: Session, delivery: Delivery) -> DeliveryAttempt | None:
    return db.scalar(
        select(DeliveryAttempt)
        .where(DeliveryAttempt.delivery_id == delivery.id, DeliveryAttempt.outcome == "in_progress")
        .limit(1)
    )


def door_code(db: Session, deliveries: list[Delivery]) -> str | None:
    """The code this shopper already holds for another package on the trip."""
    for delivery in deliveries:
        attempt = current_attempt(db, delivery)
        if attempt is not None and (code := unseal(attempt.dropoff_code_cipher)):
            return code
    return None


def start_dropoff_attempt(
    db: Session, delivery: Delivery, code: str | None = None
) -> tuple[DeliveryAttempt, str]:
    """Open the next attempt with its own code. Any attempt still open is
    closed as failed first, so an old code can never complete a new attempt.
    `code` is the one the same visit already uses for another package."""
    now = datetime.now(UTC)
    open_attempt = current_attempt(db, delivery)
    if open_attempt is not None:
        open_attempt.outcome = "failed"
        open_attempt.ended_at = now
        open_attempt.failure_reason = open_attempt.failure_reason or "superseded"
        db.flush()
    last = db.scalar(
        select(DeliveryAttempt.attempt_number)
        .where(DeliveryAttempt.delivery_id == delivery.id)
        .order_by(DeliveryAttempt.attempt_number.desc())
        .limit(1)
    )
    code = code or new_code()
    attempt = DeliveryAttempt(
        delivery_id=delivery.id,
        attempt_number=int(last or 0) + 1,
        outcome="in_progress",
        started_at=now,
        dropoff_code_cipher=seal(code),
        code_failed_attempts=0,
    )
    db.add(attempt)
    db.flush()
    return attempt, code


def end_dropoff_attempt(db: Session, delivery: Delivery, *, outcome: str, reason: str | None = None) -> None:
    attempt = current_attempt(db, delivery)
    if attempt is None:
        return
    now = datetime.now(UTC)
    attempt.outcome = outcome
    attempt.ended_at = now
    if outcome == "succeeded":
        attempt.verified_at = attempt.verified_at or now
    elif reason:
        attempt.failure_reason = reason[:160]


def dropoff_code_is_locked(db: Session, delivery: Delivery) -> bool:
    if delivery.status not in DROPOFF_CODE_VISIBLE:
        return False
    attempt = current_attempt(db, delivery)
    return attempt is not None and attempt.code_locked_at is not None


def dropoff_code_for_holder(db: Session, delivery: Delivery) -> str | None:
    if delivery.status not in DROPOFF_CODE_VISIBLE:
        return None
    attempt = current_attempt(db, delivery)
    if attempt is None or attempt.code_locked_at:
        return None
    return unseal(attempt.dropoff_code_cipher)


def reset_dropoff_code(db: Session, delivery: Delivery) -> tuple[DeliveryAttempt, str] | None:
    db.execute(
        update(DeliveryAttempt)
        .where(DeliveryAttempt.delivery_id.in_(_same_code(delivery)))
        .values(code_failed_attempts=0, code_locked_at=None)
        .execution_options(synchronize_session="fetch")
    )
    attempt = current_attempt(db, delivery)
    if attempt is None:
        return None
    code = new_code()
    for each in db.scalars(
        select(DeliveryAttempt).where(
            DeliveryAttempt.delivery_id.in_(_same_code(delivery)), DeliveryAttempt.outcome == "in_progress"
        )
    ):
        each.dropoff_code_cipher = seal(code)
        each.code_failed_attempts = 0
        each.code_locked_at = None
    return attempt, code


# --------------------------------------------------------------------------
# Attempts left, for every reader
# --------------------------------------------------------------------------


def code_state(db: Session, delivery: Delivery) -> dict:
    """{pickup: {attempts_left, locked, locked_at}, dropoff: {...} | None}.

    Safe for any audience: counts and timestamps only, never a code.
    """
    attempt = current_attempt(db, delivery)
    return {
        PICKUP: {
            "attempts_left": attempts_left(delivery.pickup_code_failed_attempts),
            "locked": delivery.pickup_code_locked_at is not None,
            "locked_at": delivery.pickup_code_locked_at,
        },
        DROPOFF: (
            {
                "attempts_left": attempts_left(dropoff_failures(db, delivery)),
                "locked": attempt.code_locked_at is not None,
                "locked_at": attempt.code_locked_at,
                "attempt_number": attempt.attempt_number,
            }
            if attempt is not None
            else None
        ),
    }


def record_code_locked(db: Session, delivery: Delivery, which: str, *, actor_user_id=None) -> None:
    db.add(
        DeliveryEvent(
            delivery_id=delivery.id,
            event="code_locked",
            from_status=delivery.status,
            to_status=delivery.status,
            actor_type="courier",
            actor_user_id=actor_user_id,
            context={"which": which, "attempts": MAX_CODE_ATTEMPTS},
        )
    )
    from app.services.delivery_realtime import queue_code_locked

    queue_code_locked(db, delivery, which)
