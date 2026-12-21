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
from app.services.push_service import build_push_data, send_expo_push_notification

if TYPE_CHECKING:
    from app.models.catalog import Store

logger = logging.getLogger(__name__)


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
        body=f"Your provider accepted {booking.booking_number}. Pay to lock in the time.",
        icon="checkmark-circle-outline",
        accent="success",
        booking=booking,
        action_label="Pay now",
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
        kind="booking_confirmed",
        title="Booking confirmed and paid",
        body=f"{booking.booking_number} is paid. Funds release once the customer confirms.",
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
        title="Confirm your service",
        body=(
            f"Your provider marked {booking.booking_number} complete. "
            "Confirm to release the payment."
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
        body=f"{amount:.2f} from {booking.booking_number} is now in your wallet.",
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
        kind="booking_cancelled",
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

    for user, body in (
        (_customer(db, booking), customer_body),
        (_provider(db, booking), provider_body),
    ):
        _notify_about(
            db,
            user,
            kind="booking_dispute_resolved",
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
