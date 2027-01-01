"""Telling both sides what just happened to a booking.

Rides the existing rails — `create_notification_event` for the in-app feed
(which already publishes over the realtime channel) and Expo push for the
device. No new channel, no separate inbox.

Every dispatch is wrapped so a failed notification cannot roll back the thing
it was announcing. A provider who misses a push still has a confirmed
booking; a booking that silently fails to confirm because an Expo call timed
out would be far worse.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from app.controllers.notification_controller import create_notification_event
from app.models import User
from app.models.service import Booking
from app.services.money_text import cedis
from app.services.push_service import build_push_data, send_expo_push_notification

if TYPE_CHECKING:
    from app.models.catalog import Store

logger = logging.getLogger(__name__)

# Both sides hear of some steps. The provider's kind ends in `_seller`, so an
# app can file it with the shop's notices; the booking opens the same way.


def _notify(
    db: Session,
    user: User | None,
    *,
    kind: str,
    title: str,
    body: str,
    icon: str,
    accent: str,
    booking: Booking,
    action_label: str | None = None,
) -> None:
    """One in-app event plus one push, neither able to break the caller."""

    if user is None:
        return

    event = None
    try:
        event = create_notification_event(
            db,
            user,
            kind=kind,
            title=title,
            body=body,
            icon=icon,
            accent=accent,
            action_label=action_label,
            route_type="booking",
            route_target_id=str(booking.id),
        )
    except Exception:
        logger.exception("Failed recording booking notification for %s", booking.id)

    try:
        send_expo_push_notification(
            user=user,
            title=title,
            body=body,
            data=build_push_data(
                push_type="booking_update",
                route_type="booking",
                route_target_id=str(booking.id),
                notification_event=event,
                extra={
                    "bookingId": str(booking.id),
                    "bookingNumber": booking.booking_number,
                    "status": booking.status,
                },
            ),
        )
    except Exception:
        logger.exception("Failed sending booking push for %s", booking.id)


def _notify_about(
    db: Session,
    user: User | None,
    *,
    kind: str,
    title: str,
    body: str,
    icon: str,
    accent: str,
    route_type: str,
    route_target_id: str,
    push_type: str,
    extra: dict | None = None,
    action_label: str | None = None,
) -> None:
    """`_notify` for things that are not a booking.

    A provider application and a dispute both need telling about, and neither
    routes to a booking screen. Same guarantee as `_notify`: a failed
    notification can never roll back the thing it was announcing.
    """

    if user is None:
        return

    event = None
    try:
        event = create_notification_event(
            db,
            user,
            kind=kind,
            title=title,
            body=body,
            icon=icon,
            accent=accent,
            action_label=action_label,
            route_type=route_type,
            route_target_id=route_target_id,
        )
    except Exception:
        logger.exception("Failed recording %s notification for %s", kind, route_target_id)

    try:
        send_expo_push_notification(
            user=user,
            title=title,
            body=body,
            data=build_push_data(
                push_type=push_type,
                route_type=route_type,
                route_target_id=route_target_id,
                notification_event=event,
                extra=extra or {},
            ),
        )
    except Exception:
        logger.exception("Failed sending %s push for %s", kind, route_target_id)


def _provider(db: Session, booking: Booking) -> User | None:
    return db.get(User, booking.provider_user_id) if booking.provider_user_id else None


def _customer(db: Session, booking: Booking) -> User | None:
    return db.get(User, booking.customer_user_id) if booking.customer_user_id else None


def notify_booking_requested(db: Session, booking: Booking) -> None:
    """A customer has asked for a slot. The provider has to answer."""

    _notify(
        db,
        _provider(db, booking),
        kind="booking_request",
        title="New booking request",
        body=f"{booking.booking_number} is waiting for you to accept or decline.",
        icon="calendar-outline",
        accent="info",
        booking=booking,
        action_label="Review request",
    )


def notify_booking_accepted(db: Session, booking: Booking) -> None:
    _notify(
        db,
        _customer(db, booking),
        kind="booking_accepted",
        title="Booking accepted",
        body=f"Your provider accepted {booking.booking_number}. Pay to keep your time.",
        icon="checkmark-circle-outline",
        accent="success",
        booking=booking,
        action_label="Pay now",
    )


def notify_booking_accepted_free(db: Session, booking: Booking) -> None:
    """Accepted, with nothing to pay first."""
    _notify(
        db,
        _customer(db, booking),
        kind="booking_confirmed",
        title="Booking confirmed",
        body=f"Your provider accepted {booking.booking_number}. There is nothing to pay.",
        icon="checkmark-circle-outline",
        accent="success",
        booking=booking,
        action_label="View booking",
    )


def notify_free_booking(db: Session, booking: Booking) -> None:
    """Booked straight into a free slot, so no payment will ever announce it."""
    _notify(
        db,
        _provider(db, booking),
        kind="booking_confirmed_seller",
        title="New booking",
        body=f"{booking.booking_number} is in your calendar. It is free, so there is no payment to wait for.",
        icon="calendar-outline",
        accent="success",
        booking=booking,
        action_label="View booking",
    )


def notify_work_started(db: Session, booking: Booking) -> None:
    _notify(
        db,
        _customer(db, booking),
        kind="booking_started",
        title="Work has started",
        body=f"Your provider started {booking.booking_number}. If they haven't, tell us from the booking.",
        icon="construct-outline",
        accent="info",
        booking=booking,
        action_label="View booking",
    )


def notify_booking_expired(db: Session, booking: Booking) -> None:
    """Nobody was there to see it happen, so both sides hear about it.

    A provider is told only of what they knew about: a request they never
    answered, or one they accepted. An unpaid instant booking never reached them.
    """
    number = booking.booking_number
    unpaid = booking.payment_deadline_at is not None
    _notify(
        db,
        _customer(db, booking),
        kind="booking_expired",
        title="Booking expired",
        body=(
            f"{number} wasn't paid for in time, so its time was let go."
            if unpaid
            else f"The provider didn't answer {number} in time. You haven't been charged."
        ),
        icon="time-outline",
        accent="warning",
        booking=booking,
        action_label="View booking",
    )
    if unpaid and booking.booking_type == "instant":
        return
    _notify(
        db,
        _provider(db, booking),
        kind="booking_expired_seller",
        title="Booking expired",
        body=(
            f"The customer didn't pay for {number} in time. That time is free again."
            if unpaid
            else f"{number} closed because its time passed without an answer."
        ),
        icon="time-outline",
        accent="warning",
        booking=booking,
    )


def notify_service_review(db: Session, booking: Booking, *, rating: int) -> None:
    _notify(
        db,
        _provider(db, booking),
        kind="booking_review",
        title="New review",
        body=f"A customer gave {rating} out of 5 for {booking.booking_number}.",
        icon="star-outline",
        accent="info",
        booking=booking,
    )


def notify_booking_declined(db: Session, booking: Booking) -> None:
    _notify(
        db,
        _customer(db, booking),
        kind="booking_declined",
        title="Booking declined",
        body=f"{booking.booking_number} was declined. You have not been charged.",
        icon="close-circle-outline",
        accent="danger",
        booking=booking,
    )


def notify_booking_confirmed(db: Session, booking: Booking) -> None:
    """Paid and held. Both sides need to know the slot is real."""

    _notify(
        db,
        _customer(db, booking),
        kind="booking_confirmed",
        title="Booking confirmed",
        body=(
            f"{booking.booking_number} is confirmed. ODOS is holding your "
            "payment until you confirm the work is done."
        ),
        icon="shield-checkmark-outline",
        accent="success",
        booking=booking,
        action_label="View booking",
    )
    _notify(
        db,
        _provider(db, booking),
        kind="booking_confirmed_seller",
        title="Booking confirmed and paid",
        body=f"{booking.booking_number} is paid. ODOS sends you the money once the customer confirms the work.",
        icon="shield-checkmark-outline",
        accent="success",
        booking=booking,
    )


def notify_work_completed(db: Session, booking: Booking) -> None:
    """The provider says it is done; the customer's confirmation pays them."""

    _notify(
        db,
        _customer(db, booking),
        kind="booking_completed",
        title="Is the work done?",
        body=(
            f"Your provider marked {booking.booking_number} complete. "
            "Confirm it to pay them."
        ),
        icon="hand-left-outline",
        accent="info",
        booking=booking,
        action_label="Confirm work",
    )


def notify_funds_released(db: Session, booking: Booking, *, amount: float) -> None:
    _notify(
        db,
        _provider(db, booking),
        kind="booking_released",
        title="Payment released",
        body=f"{cedis(amount)} from {booking.booking_number} is now in your wallet.",
        icon="wallet-outline",
        accent="success",
        booking=booking,
        action_label="View wallet",
    )


def notify_booking_cancelled(db: Session, booking: Booking, *, by_role: str) -> None:
    """Tell the other party — the one who cancelled already knows."""

    recipient = _provider(db, booking) if by_role == "customer" else _customer(db, booking)
    who = "The customer" if by_role == "customer" else "The provider"
    _notify(
        db,
        recipient,
        kind="booking_cancelled_seller" if by_role == "customer" else "booking_cancelled",
        title="Booking cancelled",
        body=f"{who} cancelled {booking.booking_number}.",
        icon="close-circle-outline",
        accent="danger",
        booking=booking,
    )


# --------------------------------------------------------------------------
# Provider applications
# --------------------------------------------------------------------------

def notify_provider_application_decided(
    db: Session, store: Store, *, decision: str, reason: str | None
) -> None:
    """Tell a vendor what a reviewer decided about their application.

    All three outcomes are worth a notification, including `request_changes`
    -- especially that one. An application sitting at `changes_requested`
    with nobody told is indistinguishable from one still in the queue, and
    the vendor is the only person who can move it.
    """

    owner = db.get(User, store.vendor_user_id) if store.vendor_user_id else None
    if owner is None:
        return

    if decision == "approve":
        title = "You are approved to offer services"
        body = "Your service listings can now be published for customers to book."
        icon, accent, action = "checkmark-circle-outline", "success", "Add a service"
    elif decision == "request_changes":
        title = "One more thing on your services application"
        body = (reason or "").strip() or "A reviewer has asked for more information."
        icon, accent, action = "information-circle-outline", "info", "Update application"
    else:
        title = "Services application not approved"
        body = (reason or "").strip() or "Your services application was not approved."
        icon, accent, action = "close-circle-outline", "danger", "Review and reapply"

    _notify_about(
        db,
        owner,
        kind=f"provider_application_{decision}",
        title=title,
        body=body,
        icon=icon,
        accent=accent,
        route_type="provider_application",
        route_target_id=str(store.id),
        push_type="provider_application",
        extra={"storeId": str(store.id), "decision": decision},
        action_label=action,
    )


# --------------------------------------------------------------------------
# Disputes
# --------------------------------------------------------------------------

def notify_dispute_raised(db: Session, booking: Booking, *, reference: str) -> None:
    """A customer has disputed completed work. The provider must answer.

    Deliberately addressed to the provider and not only to support: the
    quickest resolution to most disputes is the provider replying, and a
    complaint they never hear about reaches an administrator with one side
    of the story.
    """

    _notify_about(
        db,
        _provider(db, booking),
        kind="booking_disputed",
        title="A booking has been disputed",
        body=(
            f"{booking.booking_number} is disputed and your payment is on hold. "
            "Reply with your account of the work."
        ),
        icon="alert-circle-outline",
        accent="danger",
        route_type="booking",
        route_target_id=str(booking.id),
        push_type="booking_dispute",
        extra={
            "bookingId": str(booking.id),
            "bookingNumber": booking.booking_number,
            "disputeReference": reference,
        },
        action_label="Respond",
    )


def notify_dispute_response(db: Session, booking: Booking, *, reference: str) -> None:
    """The provider has answered. The customer should see it."""

    _notify_about(
        db,
        _customer(db, booking),
        kind="booking_dispute_response",
        title="Your provider has responded",
        body=f"There is a reply on your dispute for {booking.booking_number}.",
        icon="chatbubble-ellipses-outline",
        accent="info",
        route_type="booking",
        route_target_id=str(booking.id),
        push_type="booking_dispute",
        extra={
            "bookingId": str(booking.id),
            "bookingNumber": booking.booking_number,
            "disputeReference": reference,
        },
        action_label="View dispute",
    )


def notify_dispute_withdrawn(db: Session, booking: Booking, *, reference: str) -> None:
    _notify_about(
        db,
        _provider(db, booking),
        kind="booking_dispute_withdrawn",
        title="Dispute withdrawn",
        body=f"The customer withdrew their dispute on {booking.booking_number}.",
        icon="shield-checkmark-outline",
        accent="success",
        route_type="booking",
        route_target_id=str(booking.id),
        push_type="booking_dispute",
        extra={
            "bookingId": str(booking.id),
            "bookingNumber": booking.booking_number,
            "disputeReference": reference,
        },
        action_label="View booking",
    )


def notify_dispute_resolved(
    db: Session, booking: Booking, *, reference: str, resolution: str
) -> None:
    """Support has settled it. Both sides are told, and told the same thing."""

    if resolution == "completed":
        customer_body = (
            f"Your dispute on {booking.booking_number} was settled in the provider's "
            "favour and the payment has been released."
        )
        provider_body = (
            f"The dispute on {booking.booking_number} was settled in your favour. "
            "Your payment has been released."
        )
    else:
        customer_body = (
            f"Your dispute on {booking.booking_number} was upheld and your payment "
            "is being returned."
        )
        provider_body = (
            f"The dispute on {booking.booking_number} was upheld and the payment has "
            "been returned to the customer."
        )

    for user, body, kind in (
        (_customer(db, booking), customer_body, "booking_dispute_resolved"),
        (_provider(db, booking), provider_body, "booking_dispute_resolved_seller"),
    ):
        _notify_about(
            db,
            user,
            kind=kind,
            title="Dispute resolved",
            body=body,
            icon="shield-checkmark-outline",
            accent="info",
            route_type="booking",
            route_target_id=str(booking.id),
            push_type="booking_dispute",
            extra={
                "bookingId": str(booking.id),
                "bookingNumber": booking.booking_number,
                "disputeReference": reference,
                "resolution": resolution,
            },
            action_label="View booking",
        )


# --------------------------------------------------------------------------
# Quotations
# --------------------------------------------------------------------------
#
# A quotation is a conversation between two people who are each waiting on
# the other. Nothing announced any step of it, so a provider learned of a
# request only by opening their queue, and a customer whose quote had arrived
# was never told (INT-004). Each step now tells the party who has to act.
#
# Route types: `quotation` opens the customer's quote thread, and
# `provider_quotation` the provider's queue.


def _never_raises(fn):
    """A quotation notice must not fail the step it announces, lookups included."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            logger.exception("Failed sending %s", fn.__name__)
            return None

    return wrapper


def _quotation_provider(db: Session, quotation) -> User | None:
    from app.models.catalog import Store

    store = db.get(Store, quotation.store_id) if quotation.store_id else None
    owner_id = getattr(store, "vendor_user_id", None)
    return db.get(User, owner_id) if owner_id else None


def _quotation_customer(db: Session, quotation) -> User | None:
    return db.get(User, quotation.customer_user_id) if quotation.customer_user_id else None


def _quotation_title(db: Session, quotation) -> str:
    from app.models.service import Service

    service = db.get(Service, quotation.service_id) if quotation.service_id else None
    return getattr(service, "title", None) or "your service"


@_never_raises
def notify_quotation_requested(db: Session, quotation) -> None:
    """A customer wants a price. Only the provider can give one."""
    _notify_about(
        db,
        _quotation_provider(db, quotation),
        kind="quotation_requested",
        title="New quote request",
        body=f"A customer asked for a quote for {_quotation_title(db, quotation)} ({quotation.reference}).",
        icon="document-text-outline",
        accent="info",
        route_type="provider_quotation",
        route_target_id=str(quotation.id),
        push_type="quotation_update",
        extra={"quotationId": str(quotation.id), "reference": quotation.reference},
        action_label="Send a quote",
    )


@_never_raises
def notify_quotation_offer(db: Session, quotation, *, from_role: str, amount: float) -> None:
    """A price is on the table -- the first quote or a counter. The other side decides."""
    if from_role == "provider":
        recipient = _quotation_customer(db, quotation)
        title = "You have a quote"
        body = (
            f"{cedis(float(amount))} for {_quotation_title(db, quotation)} ({quotation.reference}). "
            "Accept it, or make a counter-offer."
        )
        route_type = "quotation"
    else:
        recipient = _quotation_provider(db, quotation)
        title = "Counter-offer on a quote"
        body = f"The customer offered {cedis(float(amount))} on {quotation.reference}."
        route_type = "provider_quotation"
    _notify_about(
        db,
        recipient,
        kind="quotation_offer",
        title=title,
        body=body,
        icon="pricetag-outline",
        accent="info",
        route_type=route_type,
        route_target_id=str(quotation.id),
        push_type="quotation_update",
        extra={"quotationId": str(quotation.id), "reference": quotation.reference},
        action_label="Review quote",
    )


@_never_raises
def notify_quotation_accepted(db: Session, quotation, *, by_role: str, booking: Booking) -> None:
    """A deal. The side that did not click accept needs to know it happened."""
    if by_role == "customer":
        recipient = _quotation_provider(db, quotation)
        body = (
            f"The customer accepted your quote {quotation.reference}. "
            f"Booking {booking.booking_number} is awaiting their payment."
        )
        route_type = "provider_quotation"
    else:
        recipient = _quotation_customer(db, quotation)
        body = (
            f"Your offer on {quotation.reference} was accepted. "
            f"Pay for booking {booking.booking_number} to confirm it."
        )
        route_type = "quotation"
    _notify_about(
        db,
        recipient,
        kind="quotation_accepted",
        title="Quote accepted",
        body=body,
        icon="checkmark-circle-outline",
        accent="success",
        route_type=route_type,
        route_target_id=str(quotation.id),
        push_type="quotation_update",
        extra={
            "quotationId": str(quotation.id),
            "bookingId": str(booking.id),
            "bookingNumber": booking.booking_number,
        },
        action_label="View booking",
    )


@_never_raises
def notify_quotation_unanswered(db: Session, quotation) -> None:
    """The customer has waited long enough and is free to ask someone else."""
    _notify_about(
        db,
        _quotation_customer(db, quotation),
        kind="quotation_expired",
        title="No answer to your request",
        body=(
            f"The provider didn't answer {quotation.reference} for "
            f"{_quotation_title(db, quotation)}, so it is closed. You can ask someone else."
        ),
        icon="time-outline",
        accent="warning",
        route_type="quotation",
        route_target_id=str(quotation.id),
        push_type="quotation_update",
        extra={"quotationId": str(quotation.id), "reference": quotation.reference},
        action_label="View request",
    )


def notify_quotation_declined(db: Session, quotation, *, by_role: str) -> None:
    """The other side is waiting for an answer, and no is one."""
    if by_role == "customer":
        recipient = _quotation_provider(db, quotation)
        body = f"The customer turned down {quotation.reference} for {_quotation_title(db, quotation)}."
        route_type = "provider_quotation"
    else:
        recipient = _quotation_customer(db, quotation)
        body = f"The provider can't take on {quotation.reference} for {_quotation_title(db, quotation)}."
        route_type = "quotation"
    _notify_about(
        db,
        recipient,
        kind="quotation_declined",
        title="Quote closed",
        body=body,
        icon="close-circle-outline",
        accent="danger",
        route_type=route_type,
        route_target_id=str(quotation.id),
        push_type="quotation_update",
        extra={"quotationId": str(quotation.id), "reference": quotation.reference},
        action_label="View quote",
    )
