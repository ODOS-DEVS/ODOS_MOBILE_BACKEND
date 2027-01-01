"""The quote-first flow: describe a job, get a price, accept it.

For work that cannot be priced from a listing — rewiring a house, catering a
wedding, a custom dress. The customer describes what they need, the provider
answers with a figure, and accepting that figure raises a real booking at the
quoted price.

The quoted amount is the one number in the services domain that legitimately
originates from a human rather than from the catalogue. It is therefore
pinned the moment it is sent: the provider cannot revise it after the
customer accepts, and the customer cannot accept a figure that has expired.
"""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.service import Booking, Service, ServiceQuotation, ServiceQuotationOffer
from app.services.finance_math import round_money
from app.services.service_booking_service import _generate_booking_number, lock_pair

#: How long a quote stands if the provider does not say otherwise. Long
#: enough for a customer to think and compare, short enough that a provider
#: is not held to last month's materials prices.
DEFAULT_QUOTE_VALIDITY_DAYS = 7
#: How long a request waits for a provider who says nothing.
UNANSWERED_REQUEST_DAYS = 14


class QuotationError(ValueError):
    """A quotation that cannot be created or moved as asked."""


def _generate_reference(db: Session) -> str:
    for _ in range(10):
        candidate = f"QTE-{secrets.randbelow(900000) + 100000}"
        if not db.scalar(
            select(ServiceQuotation.id).where(ServiceQuotation.reference == candidate)
        ):
            return candidate
    raise QuotationError("We couldn't create a quotation reference right now.")


def request_quotation(
    db: Session,
    service: Service,
    *,
    customer_user_id,
    brief: str,
    preferred_date=None,
    location_mode: str | None = None,
    location_city: str | None = None,
    budget_amount: float | None = None,
    package_id=None,
) -> ServiceQuotation:
    """A customer asks what a described job would cost.

    Allowed on any active listing, not only the quote-first ones. Asking a
    question is not the same act as booking: `booking_type` decides how the
    work is *bought*, and letting it also decide whether a customer may
    enquire is what sent every shopper on a bookable service into the bare
    chat, where nothing was tracked, nothing reached the provider's enquiry
    queue, and no price could be proposed. "Ask before you book" is a
    pre-sales question and every listing should be able to receive one.
    """

    if service.status != "active":
        raise QuotationError("This service is not currently available.")
    if not brief or not brief.strip():
        raise QuotationError("Describe what you need so the provider can price it.")

    # One open request per customer per service. Without this a customer can
    # paper the provider's inbox with the same job, and the provider cannot
    # tell which one to answer. Locked, or a double tap gets two through.
    lock_pair(db, "quotation-request", customer_user_id, service.id)
    existing = db.scalar(
        select(ServiceQuotation).where(
            ServiceQuotation.service_id == service.id,
            ServiceQuotation.customer_user_id == customer_user_id,
            ServiceQuotation.status.in_(("requested", "sent")),
        )
    )
    if existing is not None:
        raise QuotationError(
            "You already have an open request for this service."
        )

    quotation = ServiceQuotation(
        reference=_generate_reference(db),
        service_id=service.id,
        store_id=service.store_id,
        customer_user_id=customer_user_id,
        status="requested",
        customer_brief=brief.strip(),
        preferred_date=preferred_date,
        location_mode=location_mode,
        location_city=location_city,
        budget_amount=budget_amount,
        package_id=package_id,
        currency=service.currency,
    )
    db.add(quotation)
    db.flush()
    return quotation


def _quote_amount(amount) -> float:
    """A quote in cedis and pesewas: above 0, at most two decimal places (D24).

    A GHS 0 quote made a booking nobody could pay (BIZ-033); 0.001 passed the
    > 0 check and was then stored as 0.00 (BIZ-043). Never rounded here.
    """
    from app.schemas.money import parse_price

    try:
        parsed = parse_price(amount)
    except ValueError as exc:
        raise QuotationError(f"Check the amount: {exc}") from exc
    if parsed is None or parsed <= 0:
        raise QuotationError("Enter the amount you are quoting, above GH₵0.")
    return parsed


def send_quotation(
    db: Session,
    quotation: ServiceQuotation,
    *,
    amount: float,
    message: str | None = None,
    estimated_duration_minutes: int | None = None,
    validity_days: int | None = None,
    user_id=None,
    now: datetime | None = None,
) -> ServiceQuotation:
    """The provider answers with a price.

    `user_id` is who sent it, recorded on the offer. Optional because the
    quotation itself has no store relationship to read it from, and because
    the history stays readable from `actor_role` alone when it is absent.
    """

    if quotation.status not in ("requested", "sent"):
        raise QuotationError("This request can no longer be quoted.")
    amount = _quote_amount(amount)

    moment = now or datetime.now(UTC)
    days = validity_days or DEFAULT_QUOTE_VALIDITY_DAYS

    place_offer(
        quotation,
        actor_role="provider",
        user_id=user_id,
        amount=amount,
        message=message,
        estimated_duration_minutes=estimated_duration_minutes,
        now=moment,
    )
    quotation.expires_at = moment + timedelta(days=days)
    quotation.status = "sent"
    return quotation


def place_offer(
    quotation: ServiceQuotation,
    *,
    actor_role: str,
    user_id,
    amount: float,
    message: str | None = None,
    estimated_duration_minutes: int | None = None,
    now: datetime | None = None,
) -> ServiceQuotationOffer:
    """Put a number on the table, from either side.

    The customer counters as freely as the provider quotes. Anything less is
    not how work is bought here -- a provider who says "GH₵1,400, two coats,
    I supply the paint" expects "I'll buy the paint myself" back, and a system
    that only allows take-it-or-leave-it turns that into a dead request.

    Any live offer is superseded rather than deleted: the movement between
    numbers is what makes the final one feel settled instead of imposed. The
    partial unique index guarantees there is only ever one to supersede, so
    "accept" can never be ambiguous about which price it meant.

    `quoted_amount` on the quotation mirrors whichever offer is live, which is
    what keeps every existing reader -- the accept path, the booking it
    creates, the provider's list -- working without knowing offers exist.
    """

    if actor_role not in ("customer", "provider"):
        raise QuotationError("An offer comes from the customer or the provider.")
    amount = _quote_amount(amount)

    moment = now or datetime.now(UTC)

    if quotation.status in ("accepted", "declined", "withdrawn", "expired"):
        raise QuotationError("This request is closed.")
    # Only a new price from the provider brings an expired quote back, so a
    # customer's offer on one could never be accepted.
    if actor_role == "customer" and quotation.expires_at and quotation.expires_at <= moment:
        raise QuotationError("This quotation has expired. Ask for a new one.")

    for existing in quotation.offers:
        if existing.status == "pending":
            existing.status = "superseded"
            existing.responded_at = moment

    offer = ServiceQuotationOffer(
        quotation_id=quotation.id,
        created_by_user_id=user_id,
        actor_role=actor_role,
        amount=round_money(amount),
        currency=quotation.currency or "GHS",
        message=(message or "").strip() or None,
        estimated_duration_minutes=estimated_duration_minutes,
        status="pending",
    )
    # Appending to the cascading relationship is what persists this; an
    # explicit `session.add` would be redundant and would make the function
    # need a session it has no other use for.
    quotation.offers.append(offer)

    quotation.quoted_amount = offer.amount
    if estimated_duration_minutes is not None:
        quotation.estimated_duration_minutes = estimated_duration_minutes
    # Only the provider's words belong in `provider_message`; a customer's
    # counter would otherwise appear on the listing as the provider's terms.
    if actor_role == "provider":
        quotation.provider_message = offer.message
        # A new price stands as long as a first one would, not for what was left of the last.
        fresh = moment + timedelta(days=DEFAULT_QUOTE_VALIDITY_DAYS)
        if quotation.expires_at and quotation.expires_at < fresh:
            quotation.expires_at = fresh

    # A counter reopens a request the other side had let go quiet.
    if quotation.status == "requested" and actor_role == "provider":
        quotation.status = "sent"

    return offer


def live_offer(quotation: ServiceQuotation) -> ServiceQuotationOffer | None:
    """The one offer that can still be accepted, if any."""
    return next((o for o in quotation.offers if o.status == "pending"), None)


def can_accept(quotation: ServiceQuotation, *, actor_role: str) -> bool:
    """Whether this side may accept what is on the table.

    You cannot accept your own offer. Allowing it would turn "I'll do it for
    GH₵1,150" into a binding sale the other party never agreed to, which is
    not a negotiation, it is a charge.
    """
    offer = live_offer(quotation)
    if offer is None or offer.actor_role == actor_role or quotation.status not in ("requested", "sent"):
        return False
    return quotation.expires_at is None or quotation.expires_at > datetime.now(UTC)


def _assert_acceptable(quotation: ServiceQuotation, now: datetime) -> None:
    if quotation.status == "accepted":
        raise QuotationError("You have already accepted this quotation.")
    # `requested` with a price on it is a customer who named theirs first.
    if quotation.status not in ("requested", "sent"):
        raise QuotationError("There is no quotation to accept. This request is closed.")
    unpriced = quotation.status == "requested" and live_offer(quotation) is None
    if quotation.quoted_amount is None or unpriced:
        raise QuotationError("There is no quotation to accept yet.")
    if quotation.expires_at and quotation.expires_at <= now:
        # Expired quotes are refused rather than silently honoured: the
        # provider priced a job weeks ago and may no longer be able to do it
        # for that money.
        raise QuotationError("This quotation has expired. Ask for a new one.")


def accept_quotation(
    db: Session,
    quotation: ServiceQuotation,
    *,
    start_at: datetime | None = None,
    location_address: str | None = None,
    customer_note: str | None = None,
    now: datetime | None = None,
) -> Booking:
    """Accepting turns the quote into a booking at the quoted price.

    The booking is priced from `quoted_amount`, not from the listing — that
    is the entire point of a quote. Commission is applied at the platform
    rate exactly as it is for a catalogue booking, so a provider's cut does
    not depend on how the job was priced.
    """

    from app.services.service_booking_service import (
        BookingError,
        SlotTakenError,
        assert_unpaid_hold_cap,
        payment_deadline_from,
        validate_booking_start,
    )

    moment = now or datetime.now(UTC)
    # Row-lock the quotation so parallel accepts serialise: the first makes
    # the booking, the rest find it accepted. Five parallel accepts made five
    # bookings for one quote (BIZ-032).
    db.refresh(quotation, with_for_update=True)
    _assert_acceptable(quotation, moment)

    service = db.get(Service, quotation.service_id)
    if service is None or service.status != "active":
        raise QuotationError("This service is no longer available.")

    total = round_money(quotation.quoted_amount or 0.0)
    if total <= 0:
        raise QuotationError("This quotation has no price to pay. Ask the provider to quote again.")
    commission_rate = float(settings.vendor_commission_rate)
    commission_amount = round_money(total * commission_rate)

    # The same checks a catalogue booking passes (D15): a real, future,
    # bookable time and the unpaid-hold cap. Accepting used to take any
    # start_at, three days in the past included, which let the provider mark
    # the work complete at once (BIZ-011, BIZ-031). It also never set a
    # payment deadline, so the hold never lapsed (BIZ-012).
    # A booking needs a real time (D24, BIZ-042). A quote sent without a
    # duration made the start optional, so the booking had none and the
    # provider could complete it at once. The start is always required; the
    # duration falls back to the service's.
    if start_at is None:
        raise QuotationError("Choose a date and time for the work.")
    duration = int(quotation.estimated_duration_minutes or service.duration_minutes or 0)
    try:
        scheduled_end = validate_booking_start(
            db, service, start_at=start_at, duration_minutes=duration, now=moment
        )
        assert_unpaid_hold_cap(
            db,
            customer_user_id=quotation.customer_user_id,
            provider_user_id=service.vendor_user_id,
            now=moment,
        )
    except SlotTakenError:
        raise
    except BookingError as exc:
        raise QuotationError(str(exc)) from exc
    if scheduled_end is None and start_at and duration:
        scheduled_end = start_at + timedelta(minutes=duration)
    modes = service.location_modes or []
    location_mode = quotation.location_mode or (modes[0] if len(modes) == 1 else None)

    # The customer accepting is at checkout; a provider accepting a counter
    # is the moment the customer is not watching.
    accepted_offer = live_offer(quotation)
    customer_present = accepted_offer is None or accepted_offer.actor_role != "customer"

    booking = Booking(
        booking_number=_generate_booking_number(db),
        service_id=service.id,
        # The terms this booking is sold under, fixed now (D25, BIZ-046).
        cancellation_free_hours=service.cancellation_free_hours,
        cancellation_fee_percent=service.cancellation_fee_percent,
        store_id=service.store_id,
        provider_user_id=service.vendor_user_id,
        customer_user_id=quotation.customer_user_id,
        # The tier the customer started the enquiry from, carried onto the
        # booking. Without it a booking raised from a quote showed no package
        # at all -- the provider had priced "like your Basic, but bigger" and
        # the booking said only an amount.
        #
        # It does not set the price: `total` comes from `quoted_amount`, which
        # is the whole point of quoting.
        package_id=quotation.package_id,
        # Accepted quotes always need paying: the money is then held in
        # escrow like any other booking.
        status="pending_payment",
        booking_type="quote",
        scheduled_start_at=start_at,
        scheduled_end_at=scheduled_end,
        location_mode=location_mode,
        location_address=location_address,
        location_city=quotation.location_city,
        customer_note=customer_note or quotation.customer_brief,
        currency=quotation.currency,
        base_amount=total,
        addons_amount=0.0,
        total_amount=total,
        deposit_amount=0.0,
        commission_rate=commission_rate,
        commission_amount=commission_amount,
        provider_net_amount=round_money(total - commission_amount),
        pricing_breakdown={
            "source": "quotation",
            "quotation_reference": quotation.reference,
            "quoted_amount": total,
            "commission_rate": commission_rate,
            "commission_amount": commission_amount,
        },
        payment_deadline_at=payment_deadline_from(
            moment, customer_present=customer_present, start_at=start_at
        ),
    )
    db.add(booking)
    db.flush()

    # Close the thread with the accept. Leaving the offer `pending` would
    # keep an acceptable price on a quotation that has already become a
    # booking, and the partial unique index would then refuse the next
    # counter on a request nobody can counter anyway.
    accepted = live_offer(quotation)
    if accepted is not None:
        accepted.status = "accepted"
        accepted.responded_at = datetime.now(UTC)

    quotation.status = "accepted"
    quotation.booking_id = booking.id
    db.flush()
    return booking


def decline_quotation(quotation: ServiceQuotation, *, by_provider: bool = False) -> None:
    if quotation.status in ("accepted", "declined", "withdrawn"):
        raise QuotationError("This quotation is already closed.")
    offer = live_offer(quotation)
    if offer is not None:
        offer.status = "rejected"
        offer.responded_at = datetime.now(UTC)
    quotation.status = "withdrawn" if by_provider else "declined"


def expire_stale_quotations(db: Session, *, now: datetime | None = None) -> int:
    """Close quotes nobody acted on. Returns how many."""

    moment = now or datetime.now(UTC)
    stale = db.scalars(
        select(ServiceQuotation).where(
            ServiceQuotation.status == "sent",
            ServiceQuotation.expires_at.is_not(None),
            ServiceQuotation.expires_at <= moment,
        )
    ).all()
    for quotation in stale:
        quotation.status = "expired"
    return len(stale)


def close_unanswered_requests(
    db: Session, *, now: datetime | None = None
) -> list[ServiceQuotation]:
    """Close requests the provider never priced, so the customer can look elsewhere."""

    moment = now or datetime.now(UTC)
    unanswered = list(
        db.scalars(
            select(ServiceQuotation).where(
                ServiceQuotation.status == "requested",
                ServiceQuotation.updated_at <= moment - timedelta(days=UNANSWERED_REQUEST_DAYS),
            )
        ).all()
    )
    for quotation in unanswered:
        quotation.status = "expired"
    return unanswered
