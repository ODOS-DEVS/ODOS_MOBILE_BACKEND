"""Creating and moving bookings.

The one place the four engines meet: `service_pricing` says what it costs,
`service_availability` says whether the time is free, `service_booking_state`
says who may change what, and this module writes the result down and records
why.

Everything a customer sends is treated as a *request*: which service, which
package, which extras, when. Prices, durations and commission are
read from the database and computed here. Nothing monetary crosses the wire
inbound.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.service import (
    BLOCKING_BOOKING_STATUSES,
    Booking,
    BookingAddon,
    BookingStatusEvent,
    Service,
)
from app.services.service_availability import (
    AvailabilityError,
    TimeTakenError,
    assert_lead_time_respected,
    assert_slot_bookable,
    works_alone,
)
from app.services.service_booking_state import (
    BookingTransitionError,
    assert_transition,
)
from app.services.service_pricing import (
    AddonSelection,
    PriceQuote,
    PricingError,
    quote_booking,
)

#: The only payment provider for service bookings.
#:
#: Named here rather than read from a per-request default so that a change to
#: the order-side default can never silently route booking money through a
#: different processor. KutanaPay is the platform's live collections provider;
#: there is no second gateway to fall back to by design.
BOOKING_PAYMENT_PROVIDER = "kutanapay"

#: How long a customer has to pay before the slot goes back on sale. Long
#: enough to finish a mobile-money prompt on a poor connection, short enough
#: that an abandoned checkout does not hold a Saturday morning hostage.
PAYMENT_WINDOW_MINUTES = 20


class BookingError(ValueError):
    """A booking that cannot be created or moved as asked."""


class SlotTakenError(BookingError):
    """Lost the race for a slot. Distinct so callers can offer alternatives."""


class DuplicateRequestError(BookingError):
    """This customer already has an open request for this exact time.

    Distinct from `SlotTakenError`: nobody else took the slot, and suggesting
    "choose another slot" would be wrong. The request they already sent is
    still waiting on the provider.
    """


@dataclass(frozen=True)
class BookingRequest:
    """What the customer asked for. No amounts — those are computed."""

    service_id: str
    customer_user_id: object
    package_id: str | None = None
    addons: tuple[AddonSelection, ...] = ()
    hours: float | None = None
    start_at: datetime | None = None
    location_mode: str | None = None
    location_address: str | None = None
    location_city: str | None = None
    customer_note: str | None = None
    #: When the customer would like it, for services with no slot to pick.
    preferred_date: object | None = None
    preferred_time_window: str | None = None
    #: Client-generated, one per attempt. See `Booking.idempotency_key`.
    idempotency_key: str | None = None


def _generate_booking_number(db: Session) -> str:
    # Mirrors `_generate_order_number`: a short human reference, retried on
    # the unlikely collision rather than coordinated through a sequence.
    for _ in range(10):
        candidate = f"BKG-{secrets.randbelow(900000) + 100000}"
        if not db.scalar(select(Booking.id).where(Booking.booking_number == candidate)):
            return candidate
    raise BookingError("We couldn't create a booking reference right now.")


def _initial_status(service: Service, quote: PriceQuote) -> str:
    """Where a new booking starts, given how the service is sold."""

    if service.booking_type == "request":
        # The provider has to agree before anything else happens, including
        # payment -- asking for money before acceptance is how refunds start.
        return "pending_provider"
    if service.booking_type == "instant":
        return "pending_payment" if quote.requires_payment_to_confirm else "confirmed"
    # Quote and consultation bookings are raised elsewhere, from an accepted
    # quotation; they never begin life as a direct booking.
    raise BookingError("This service is not booked directly.")


def _validate_location(service: Service, request: BookingRequest) -> None:
    modes = service.location_modes or []
    if not modes:
        return
    if request.location_mode is None:
        raise BookingError("Choose where the service should happen.")
    if request.location_mode not in modes:
        raise BookingError("This provider does not offer that location option.")
    # Only ask for an address when someone has to travel to one. An online
    # tutor has no use for the customer's street.
    if request.location_mode == "customer" and not (request.location_address or "").strip():
        raise BookingError("Add the address the provider should come to.")


def _requires_payment_before_confirming(booking: Booking) -> bool:
    """Whether confirming this booking would hold a slot against no money.

    True only when the service is sold upfront and nothing has been collected.
    A free consultation has nothing to pay and must stay confirmable, and a
    booking that is already part-paid has a real payment behind it.
    """

    service = booking.service
    timing = getattr(service, "payment_timing", "upfront") if service else "upfront"
    if timing != "upfront":
        return False
    if (booking.total_amount or 0) <= 0:
        return False
    return (booking.amount_paid or 0) <= 0


#: How long before the agreed time a provider may say the work has begun.
EARLIEST_START = timedelta(hours=12)


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _assert_timely(booking: Booking, to_status: str, now: datetime) -> None:
    """A provider can't accept a time that has gone, or start work days early.

    Starting takes the customer's own cancellation away, so it can't be done
    the moment they pay for a job next week.
    """
    start = booking.scheduled_start_at
    if start is None:
        return
    start = _aware(start)
    if booking.status == "pending_provider" and to_status in ("pending_payment", "confirmed") and start <= now:
        raise BookingTransitionError(
            "The time they asked for has passed. Decline this request and agree a new time with them."
        )
    if to_status == "in_progress" and start - now > EARLIEST_START:
        raise BookingTransitionError("It's too early to start this one. You can start it on the day.")


def record_status_change(
    db: Session,
    booking: Booking,
    *,
    to_status: str,
    actor_role: str,
    actor_user_id=None,
    note: str | None = None,
    metadata: dict | None = None,
) -> BookingStatusEvent:
    """Move a booking, enforcing the state machine, and log who did it."""

    assert_transition(booking.status, to_status, actor_role=actor_role)

    # A booking paid for upfront may not reach `confirmed` with nothing held.
    #
    # The state machine allows `pending_provider -> confirmed` because some
    # services are settled after the work, and for those acceptance alone is
    # enough to hold the slot. On a service that takes payment upfront that
    # same move skips the payment entirely: the vendor's "Accept booking"
    # confirmed a GH₵0 booking, the customer was never asked to pay, and the
    # provider later marked work complete against an empty escrow.
    #
    # Enforced here rather than by hiding a button, because the button is not
    # the authority and a second client would reintroduce it. `system` is
    # exempt: that is payment verification itself, which is the one path that
    # legitimately confirms a booking, and it has just taken the money.
    if (
        to_status == "confirmed"
        and actor_role not in ("system", "admin")
        and _requires_payment_before_confirming(booking)
    ):
        raise BookingTransitionError(
            "This booking has not been paid for. Accept it and ask the customer "
            "to pay, and it confirms itself once the payment lands."
        )

    if actor_role == "provider":
        _assert_timely(booking, to_status, datetime.now(UTC))
    if booking.status == "pending_provider" and to_status in BLOCKING_BOOKING_STATUSES:
        _assert_solo_time_free(db, booking)

    # Work cannot be finished before it was due to start (BIZ-011, D6).
    # Completion starts the escrow's grace clock, so a provider marking a
    # booking done the day it was made could have the money auto-released
    # before the appointment came round. `system` and `admin` are exempt: the
    # services desk resolves disputes with a recorded reason.
    if to_status == "completed" and actor_role not in ("system", "admin"):
        start = booking.scheduled_start_at
        # A quote booking with no start time has not started (D24, BIZ-042):
        # it used to skip this check entirely. Catalogue bookings of a service
        # with no appointment length may legitimately have no start.
        if start is None and booking.booking_type == "quote":
            raise BookingTransitionError(
                "This booking has no scheduled time yet, so it can't be marked complete. "
                "Agree a time with the customer first."
            )
        if start is not None:
            if start.tzinfo is None:
                start = start.replace(tzinfo=UTC)
            if start > datetime.now(UTC):
                raise BookingTransitionError(
                    "This booking hasn't started yet. Mark it complete once the work "
                    "is done, after the scheduled start."
                )

    event = BookingStatusEvent(
        booking_id=booking.id,
        from_status=booking.status,
        to_status=to_status,
        actor_role=actor_role,
        actor_user_id=actor_user_id,
        note=note,
        metadata_json=metadata,
    )
    db.add(event)

    now = datetime.now(UTC)
    booking.status = to_status
    if to_status == "pending_payment":
        # An accepted request now holds its slot against a payment, so it gets
        # the same payment window as an instant booking. Without one it was
        # never expired and held the slot for good (BIZ-031, D15).
        booking.payment_deadline_at = payment_deadline_from(
            now, customer_present=False, start_at=booking.scheduled_start_at
        )
    elif to_status == "confirmed":
        booking.confirmed_at = now
        # The slot is held on its own merit now, not by a payment timer.
        booking.payment_deadline_at = None
    elif to_status == "in_progress":
        booking.started_at = now
    elif to_status == "completed":
        booking.completed_at = now
    elif to_status in ("cancelled", "declined", "expired"):
        booking.cancelled_at = now
        booking.cancelled_by = actor_role
        if note:
            booking.cancellation_reason = note[:500]
        # A paid booking that does not go ahead gives the money back, whoever
        # cancelled it, a dispute ruling included (BIZ-029, D15). Before this,
        # nothing refunded it and the escrow held the payment for good.
        if (booking.amount_paid or 0) > 0:
            from app.services.booking_refund_service import policy_refund_share, refund_booking_to_wallet

            # D23: a customer's own cancellation follows the service's
            # cancellation terms. Provider declines and cancellations, expiry,
            # late payments and admin rulings always refund in full.
            share = 1.0
            if to_status == "cancelled" and actor_role == "customer":
                share = policy_refund_share(booking, booking.service or db.get(Service, booking.service_id), now=now)
            refund_booking_to_wallet(
                db,
                booking,
                reason=(
                    "The booking was cancelled, so its payment has been returned."
                    if share >= 1
                    else "The booking was cancelled inside the provider's notice window, "
                    "so part of the payment is kept as a cancellation fee."
                ),
                share=share,
            )

    return event


#: Unpaid instant-booking holds one customer may keep with one provider.
MAX_UNPAID_HOLDS_PER_PROVIDER = 2


def validate_booking_start(
    db: Session,
    service: Service,
    *,
    start_at: datetime | None,
    duration_minutes: int,
    now: datetime | None = None,
) -> datetime | None:
    """Check a start time the way every booking must, and return its end.

    Shared by catalogue bookings and accepted quotations (D15): a quotation
    used to take any `start_at`, even three days in the past, with no slot or
    lead-time check (BIZ-031), which also let work be "completed" before it
    was due (BIZ-011 bypass).
    """
    scheduled_end = None
    if duration_minutes > 0:
        if start_at is None:
            raise BookingError("Choose a date and time.")
        _hold_solo_calendar(db, service.store_id)
        try:
            scheduled_end = assert_slot_bookable(
                db,
                service,
                start_at=start_at,
                duration_minutes=duration_minutes,
                now=now,
            )
        except TimeTakenError as exc:
            raise SlotTakenError(str(exc)) from exc
        except AvailabilityError as exc:
            raise BookingError(str(exc)) from exc
    elif start_at is not None:
        # A service with no appointment length has no windows to check, so the full slot guard
        # does not apply -- but the time still has to be a time someone could turn up at.
        #
        # Without this, `start_at` was stored unchecked whenever duration was 0: a booking
        # created on 21 December was accepted with a scheduled start of 16 December, five days
        # earlier, and persisted that way. A date already past cannot be attended, cannot be
        # cancelled "in time", and sits in the provider's calendar as work that was never
        # possible.
        #
        # Only the notice rule is applied here, which is the part that does not depend on
        # windows. `lead_time_hours` already carries the provider's answer to "how much warning
        # do I need", and 0 for a provider who takes immediate work still rules out the past.
        try:
            assert_lead_time_respected(service, start_at=start_at, now=now)
        except AvailabilityError as exc:
            raise BookingError(str(exc)) from exc
    return scheduled_end


def _hold_solo_calendar(db: Session, store_id: str) -> bool:
    """Whether one person does every service here. If so, nobody else can take
    their time until this commits: the database's own overlap rule only sees
    one service at a time."""
    if not works_alone(db, store_id):
        return False
    lock_pair(db, "solo-calendar", store_id, "")
    return True


def _assert_solo_time_free(db: Session, booking: Booking) -> None:
    """A person working alone can't accept two jobs for the same time."""
    start, end = booking.scheduled_start_at, booking.scheduled_end_at
    if start is None or end is None or not _hold_solo_calendar(db, booking.store_id):
        return
    if db.scalar(
        select(Booking.id)
        .where(
            Booking.store_id == booking.store_id,
            Booking.id != booking.id,
            Booking.status.in_(BLOCKING_BOOKING_STATUSES),
            Booking.scheduled_start_at < end,
            Booking.scheduled_end_at > start,
        )
        .limit(1)
    ):
        raise SlotTakenError(
            "You already have another booking at that time. Decline this one and agree a new time with them."
        )


def lock_pair(db: Session, what: str, one: object, other: object) -> None:
    """Hold everyone else doing the same thing for the same two until this commits."""
    digest = hashlib.blake2b(f"{what}:{one}:{other}".encode(), digest_size=8).digest()
    db.execute(select(func.pg_advisory_xact_lock(int.from_bytes(digest, "big", signed=True))))


def assert_unpaid_hold_cap(
    db: Session,
    *,
    customer_user_id,
    provider_user_id,
    now: datetime | None = None,
) -> None:
    """At most MAX_UNPAID_HOLDS_PER_PROVIDER unpaid holds per customer and provider.

    BIZ-012 (D6). An unpaid booking holds its slot until the payment deadline,
    and nothing limited how many one account could take: five holds emptied a
    provider's day, and they could be re-taken the moment they lapsed. Holds
    that expire or are paid stop counting, so the cap releases itself.

    The count runs under a transaction-scoped advisory lock on the
    (customer, provider) pair. Without it, five parallel requests all counted
    zero and three got through (BIZ-012 reopen). The lock is held until the
    caller commits.
    """
    lock_pair(db, "booking-hold", customer_user_id, provider_user_id)

    open_holds = int(
        db.scalar(
            select(func.count(Booking.id)).where(
                Booking.customer_user_id == customer_user_id,
                Booking.provider_user_id == provider_user_id,
                Booking.status == "pending_payment",
                # Past its deadline it is lapsed, even before the sweep runs.
                or_(
                    Booking.payment_deadline_at.is_(None),
                    Booking.payment_deadline_at > (now or datetime.now(UTC)),
                ),
            )
        )
        or 0
    )
    if open_holds >= MAX_UNPAID_HOLDS_PER_PROVIDER:
        raise BookingError(
            "You already have a booking with this provider waiting for payment. "
            "Pay for it or cancel it before booking another time."
        )


#: How long a customer has to pay once the *provider* has said yes: a request
#: accepted, or a customer's counter-offer agreed to. The customer may not be
#: looking at the app at that moment, so 20 minutes would expire most of them.
ACCEPTED_BY_PROVIDER_PAYMENT_WINDOW = timedelta(hours=24)


def payment_deadline_from(
    now: datetime | None = None, *, customer_present: bool = True, start_at: datetime | None = None
) -> datetime:
    """When an unpaid booking lets go of its slot.

    20 minutes when the customer has just booked and is at checkout; 24 hours
    when the provider's acceptance is what made it payable. Never later than
    the work itself, which can't be paid for once its time has passed.
    """
    window = (
        timedelta(minutes=PAYMENT_WINDOW_MINUTES)
        if customer_present
        else ACCEPTED_BY_PROVIDER_PAYMENT_WINDOW
    )
    deadline = (now or datetime.now(UTC)) + window
    return min(deadline, _aware(start_at)) if start_at else deadline


def create_booking(
    db: Session,
    service: Service,
    request: BookingRequest,
    *,
    now: datetime | None = None,
) -> Booking:
    """Price, validate and write a booking. Caller commits."""

    if service.status != "active":
        raise BookingError("This service is not currently bookable.")
    if service.id != request.service_id:
        raise BookingError("Service mismatch.")

    try:
        quote = quote_booking(
            service,
            package_id=request.package_id,
            addons=list(request.addons),
            hours=request.hours,
        )
    except PricingError as exc:
        raise BookingError(str(exc)) from exc

    _validate_location(service, request)

    scheduled_end = validate_booking_start(
        db,
        service,
        start_at=request.start_at,
        duration_minutes=quote.duration_minutes,
        now=now,
    )

    # A provider cannot buy from themselves.
    #
    # Nothing refused it before, and the booking that resulted could not be
    # acted on: `_load_booking_for` matches the customer first, so the vendor
    # was resolved as the customer and their own Accept came back "You do not
    # have permission to make that change".
    #
    # Refused at creation rather than papered over in the UI, because the
    # money is the real objection: the escrow would hold their own payment,
    # commission would be taken on it, and their wallet credited from their
    # own card. That is a financial record nobody can read and a hold that
    # protects no one.
    if (
        service.vendor_user_id is not None
        and request.customer_user_id == service.vendor_user_id
    ):
        raise BookingError(
            "You can't book your own service. Ask a colleague or a test "
            "account to make the booking instead."
        )

    status = _initial_status(service, quote)

    # One shopper may hold at most MAX_UNPAID_HOLDS_PER_PROVIDER unpaid slots
    # with a provider at once (BIZ-012, decision D6). An instant booking holds
    # its slot until the payment deadline, and nothing limited how many one
    # account could take: five holds emptied a provider's day, and they could
    # be re-taken the moment they lapsed. Holds that expire or are paid stop
    # counting, so the cap releases itself.
    if status == "pending_payment" and service.vendor_user_id is not None:
        assert_unpaid_hold_cap(
            db,
            customer_user_id=request.customer_user_id,
            provider_user_id=service.vendor_user_id,
            now=now,
        )

    # Asking twice for the same time is not a second booking. Checked here so
    # the answer is a sentence rather than a constraint violation;
    # `uq_bookings_one_open_request` is what actually holds the line when two
    # of these race.
    if status == "pending_provider" and request.start_at is not None:
        already_asked = db.scalar(
            select(Booking.id)
            .where(
                Booking.service_id == service.id,
                Booking.customer_user_id == request.customer_user_id,
                Booking.scheduled_start_at == request.start_at,
                Booking.status == "pending_provider",
            )
            .limit(1)
        )
        if already_asked is not None:
            raise DuplicateRequestError(DUPLICATE_REQUEST_MESSAGE)

    booking = Booking(
        booking_number=_generate_booking_number(db),
        service_id=service.id,
        # The terms this booking is sold under, fixed now (D25, BIZ-046).
        cancellation_free_hours=service.cancellation_free_hours,
        cancellation_fee_percent=service.cancellation_fee_percent,
        store_id=service.store_id,
        provider_user_id=service.vendor_user_id,
        customer_user_id=request.customer_user_id,
        package_id=request.package_id,
        status=status,
        booking_type=service.booking_type,
        scheduled_start_at=request.start_at,
        scheduled_end_at=scheduled_end,
        location_mode=request.location_mode,
        location_address=request.location_address,
        location_city=request.location_city,
        customer_note=request.customer_note,
        preferred_date=request.preferred_date,
        preferred_time_window=request.preferred_time_window,
        idempotency_key=request.idempotency_key,
        currency=quote.currency,
        base_amount=quote.base_amount,
        addons_amount=quote.addons_amount,
        total_amount=quote.total_amount,
        commission_rate=quote.commission_rate,
        commission_amount=quote.commission_amount,
        provider_net_amount=quote.provider_net_amount,
        pricing_breakdown=quote.breakdown,
        payment_deadline_at=payment_deadline_from(now, start_at=request.start_at) if status == "pending_payment" else None,
    )
    db.add(booking)
    db.flush()  # surface the overlap constraint here, not at commit

    for priced in quote.addons:
        db.add(
            BookingAddon(
                booking_id=booking.id,
                addon_id=priced.addon_id,
                title=priced.title,
                unit_price=priced.unit_price,
                quantity=priced.quantity,
                duration_minutes=priced.duration_minutes,
                line_total=priced.line_total,
            )
        )

    db.add(
        BookingStatusEvent(
            booking_id=booking.id,
            from_status=None,
            to_status=status,
            actor_role="customer",
            actor_user_id=request.customer_user_id,
            note="Booking created",
        )
    )

    return booking


#: The exclusion constraint that holds a slot once a booking is real.
#:
#: It covers `pending_payment`, `confirmed` and `in_progress` only -- an
#: unaccepted request deliberately does not reserve anything, so two customers
#: may both ask for the same time and the provider chooses between them.
SLOT_OVERLAP_CONSTRAINT = "ix_bookings_no_overlap"

SLOT_TAKEN_MESSAGE = "That time is already booked. Please choose another slot."


#: The partial unique index behind `Booking.idempotency_key`.
IDEMPOTENCY_CONSTRAINT = "uq_bookings_customer_idempotency"

#: One open request per customer, per service, per start time -- see the index
#: comment on `Booking`. Backstops the pre-check in `create_booking`, which
#: cannot be atomic with the insert: eight concurrent POSTs for one slot all
#: passed that check before this index existed.
ONE_OPEN_REQUEST_CONSTRAINT = "uq_bookings_one_open_request"

DUPLICATE_REQUEST_MESSAGE = (
    "You have already asked for this time. The provider has not answered yet."
)


def _is_slot_collision(exc: IntegrityError) -> bool:
    return SLOT_OVERLAP_CONSTRAINT in str(exc.orig)


def _is_duplicate_request_collision(exc: IntegrityError) -> bool:
    return ONE_OPEN_REQUEST_CONSTRAINT in str(exc.orig)


def is_idempotency_collision(exc: IntegrityError) -> bool:
    """Whether this failure is a replay of a booking already made.

    Not an error in any sense the customer should hear about: it means the
    same attempt arrived twice and the first one won. The caller returns the
    booking that exists rather than reporting a failure for a booking that
    succeeded.
    """

    return IDEMPOTENCY_CONSTRAINT in str(exc.orig)


def find_by_idempotency_key(
    db: Session, *, customer_user_id, idempotency_key: str | None
) -> Booking | None:
    """The booking this attempt already made, if it made one."""

    if not idempotency_key:
        return None
    return db.scalar(
        select(Booking).where(
            Booking.customer_user_id == customer_user_id,
            Booking.idempotency_key == idempotency_key,
        )
    )


def commit_or_slot_taken(db: Session) -> None:
    """Commit, turning a lost-slot collision into something a client can say.

    Any write that can move a booking into a slot-holding status needs this,
    not just the insert. Accepting a second request for a time already
    confirmed collides on exactly the same constraint, and without this the
    provider is shown "Something went wrong on our end" for a situation the
    system understands perfectly well -- so they retry, and are told the same
    thing again.
    """

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if _is_slot_collision(exc):
            raise SlotTakenError(SLOT_TAKEN_MESSAGE) from exc
        raise


def create_booking_safely(
    db: Session,
    service: Service,
    request: BookingRequest,
    *,
    now: datetime | None = None,
) -> Booking:
    """`create_booking`, translating a lost slot race into a clear error.

    The availability check and the insert cannot be atomic, so two customers
    can both pass the check. The database rejects the second via
    `ix_bookings_no_overlap`; this turns that into something a UI can say out
    loud instead of a 500.

    The same is true of one customer sending the same request twice at once:
    `uq_bookings_one_open_request` rejects the duplicate, and that is a
    different sentence to say than "the slot is gone".
    """

    try:
        return create_booking(db, service, request, now=now)
    except IntegrityError as exc:
        db.rollback()
        if _is_slot_collision(exc):
            raise SlotTakenError(SLOT_TAKEN_MESSAGE) from exc
        if _is_duplicate_request_collision(exc):
            raise DuplicateRequestError(DUPLICATE_REQUEST_MESSAGE) from exc
        raise


def mark_paid(
    db: Session,
    booking: Booking,
    *,
    amount: float,
    purpose: str = "full",
) -> None:
    """Apply a verified payment. Only ever called after backend verification.

    A booking is paid in full or not at all, so there is no partial state to
    track: the money arrives once, Odos holds it, and the booking confirms.
    The customer's protection comes from the hold, not from withholding part
    of the price -- see `service_escrow`.

    Idempotent against a replayed webhook: a booking already past
    `pending_payment` is not advanced again.
    """

    booking.amount_paid = round(booking.amount_paid + amount, 2)

    # A tolerance of a pesewa absorbs the rounding a gateway applies when it
    # converts to and from subunits; without it an exact payment can look
    # a fraction short and leave the booking stuck unconfirmed.
    if booking.amount_paid + 0.01 >= booking.total_amount:
        booking.payment_status = "paid"

    if (
        booking.status == "pending_payment"
        and booking.payment_status == "paid"
    ):
        record_status_change(
            db,
            booking,
            to_status="confirmed",
            actor_role="system",
            note="Payment verified and held by ODOS",
            metadata={"amount": amount, "purpose": purpose},
        )


def expire_stale_bookings(db: Session, *, now: datetime | None = None) -> int:
    """How many bookings `expire_overdue_bookings` closed."""
    return len(expire_overdue_bookings(db, now=now))


def expire_overdue_bookings(db: Session, *, now: datetime | None = None) -> list[Booking]:
    """Close unpaid bookings past their deadline, and requests nobody answered in time.

    Opening a booking screen must not reserve a slot indefinitely; this is
    what makes `payment_deadline_at` mean anything. A request whose time has
    come and gone would otherwise wait on the provider for good.

    Rows someone is paying for or answering right now are left for the next
    round, and re-read once locked.
    """

    moment = now or datetime.now(UTC)
    stale = db.scalars(
        select(Booking)
        .where(
            or_(
                and_(Booking.status == "pending_payment", Booking.payment_deadline_at < moment),
                and_(
                    Booking.status == "pending_provider",
                    or_(
                        Booking.scheduled_start_at < moment,
                        and_(
                            Booking.scheduled_start_at.is_(None),
                            # Accra keeps UTC all year.
                            Booking.preferred_date < moment.astimezone(UTC).date(),
                        ),
                    ),
                ),
            )
        )
        .with_for_update(of=Booking, skip_locked=True)
        .execution_options(populate_existing=True)
    ).all()
    expired: list[Booking] = []

    from sqlalchemy import update

    from app.models import PaymentTransaction

    for booking in stale:
        # A customer who paid between the sweep's read and now keeps the
        # slot: money already taken outranks the timer.
        if booking.amount_paid > 0:
            continue
        record_status_change(
            db,
            booking,
            to_status="expired",
            actor_role="system",
            note="Payment window elapsed" if booking.status == "pending_payment" else "Not answered in time",
        )
        expired.append(booking)
        # Like orders (D13): the open checkout is closed with the booking. If
        # the money lands anyway, payment confirmation refunds it (BIZ-030).
        db.execute(
            update(PaymentTransaction)
            .where(
                PaymentTransaction.booking_id == booking.id,
                PaymentTransaction.status.in_(("initialized", "pending")),
            )
            .values(status="expired", gateway_response="Payment window closed; the booking expired.")
        )

    return expired
