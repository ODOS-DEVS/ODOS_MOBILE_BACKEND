"""Administering the services marketplace.

Covers what operators need that neither side of a booking can do for itself:
settling disputes, approving listings into the public catalogue, verifying
providers, and maintaining the category tree every client reads.

Authorization is by feature band, like the rest of the admin surface. The one
rule stated here rather than inherited: resolving a dispute moves money, so it
goes through the same escrow release the customer's confirmation uses — an
admin cannot pay a provider by editing a status field.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.models import User
from app.models.catalog import Store
from app.models.service import (
    Booking,
    BookingDispute,
    Service,
    ServiceCategory,
    ServiceQuotation,
    ServiceReview,
)
from app.schemas.service import PROVIDER_VERIFICATIONS
from app.services.service_booking_service import record_status_change
from app.services.service_booking_state import BookingTransitionError
from app.services.service_disputes import open_dispute_for, settle
from app.services.service_escrow import RELEASE_ADMIN, confirm_and_release
from app.services.service_notifications import (
    notify_booking_cancelled,
    notify_dispute_resolved,
    notify_funds_released,
)


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _not_found(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug[:80]


# --------------------------------------------------------------------------
# Categories
# --------------------------------------------------------------------------

def list_all_categories(db: Session) -> list[ServiceCategory]:
    """Including inactive ones — admins maintain the tree, not browse it."""

    return list(
        db.scalars(
            select(ServiceCategory).order_by(
                ServiceCategory.sort_order, ServiceCategory.title
            )
        )
    )


def create_category(db: Session, payload) -> ServiceCategory:
    slug = _slugify(payload.slug or payload.title)
    if db.scalar(select(ServiceCategory.id).where(ServiceCategory.slug == slug)):
        raise _bad_request("A category with that slug already exists.")
    if payload.parent_id and not db.get(ServiceCategory, payload.parent_id):
        raise _bad_request("That parent category does not exist.")

    category = ServiceCategory(
        id=f"svccat_{uuid.uuid4().hex[:16]}",
        **{**payload.model_dump(), "slug": slug},
    )
    db.add(category)
    db.commit()
    db.refresh(category)
    return category


def update_category(db: Session, category_id: str, payload) -> ServiceCategory:
    category = db.get(ServiceCategory, category_id)
    if category is None:
        raise _not_found("Category not found.")

    data = payload.model_dump(exclude_unset=True)
    if "parent_id" in data and data["parent_id"] == category_id:
        # A category that parents itself disappears from every tree walk.
        raise _bad_request("A category cannot be its own parent.")
    if "slug" in data and data["slug"]:
        data["slug"] = _slugify(data["slug"])
        clash = db.scalar(
            select(ServiceCategory.id).where(
                ServiceCategory.slug == data["slug"], ServiceCategory.id != category_id
            )
        )
        if clash:
            raise _bad_request("A category with that slug already exists.")

    for field, value in data.items():
        setattr(category, field, value)
    db.commit()
    db.refresh(category)
    return category


def deactivate_category(db: Session, category_id: str) -> ServiceCategory:
    """Hide a category rather than delete it.

    Deleting would orphan every listing filed under it and break the links
    customers have already shared. Deactivating removes it from discovery
    while the listings stay reachable and re-filable.
    """

    category = db.get(ServiceCategory, category_id)
    if category is None:
        raise _not_found("Category not found.")
    category.is_active = False
    db.commit()
    db.refresh(category)
    return category


# --------------------------------------------------------------------------
# Listing moderation
# --------------------------------------------------------------------------

def list_services_for_admin(
    db: Session,
    *,
    status_filter: str | None = None,
    store_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Service]:
    stmt = (
        select(Service)
        # Packages too: `from_price` is the cheapest active one, and the
        # table was showing `base_price`, which disagrees with the storefront
        # wherever a menu exists.
        .options(selectinload(Service.images), selectinload(Service.packages))
        .order_by(Service.created_at.desc())
        .limit(min(limit, 200))
        .offset(max(offset, 0))
    )
    if status_filter:
        stmt = stmt.where(Service.status == status_filter)
    if store_id:
        stmt = stmt.where(Service.store_id == store_id)

    rows = list(db.scalars(stmt))
    if not rows:
        return rows

    # `Service.booking_count` is a column nothing has ever incremented, so the
    # Bookings column read 0 for every listing -- PGL showed 0 against five
    # real bookings. Counted live here rather than backfilled: a denormalised
    # counter has to be maintained on creation, cancellation, expiry and
    # decline, and a number that is only sometimes right is worse for an
    # operator than one that is always computed.
    #
    # One grouped query for the page, not one per row.
    counts = dict(
        db.execute(
            select(Booking.service_id, func.count(Booking.id))
            .where(Booking.service_id.in_([row.id for row in rows]))
            .group_by(Booking.service_id)
        ).all()
    )
    for row in rows:
        row.booking_count = int(counts.get(row.id, 0))

    return rows


def set_service_admin_status(
    db: Session, service_id: str, new_status: str, *, reason: str | None = None
) -> Service:
    """Approve, reject or suspend a listing.

    Only an admin can move a listing to `active`; a provider submitting for
    review cannot approve themselves. Existing bookings are deliberately
    untouched — suspending a listing stops new bookings, it does not cancel
    work people have already paid for.
    """

    allowed = {"active", "rejected", "paused", "archived", "pending_review"}
    if new_status not in allowed:
        raise _bad_request(f"Status must be one of {', '.join(sorted(allowed))}.")

    service = db.get(Service, service_id)
    if service is None:
        raise _not_found("Service not found.")

    if new_status == "rejected" and not (reason or "").strip():
        # A rejection the provider cannot act on just generates a support
        # ticket, so the reason is required rather than optional.
        raise _bad_request("Give a reason so the provider can fix the listing.")

    service.status = new_status
    service.rejection_reason = reason if new_status == "rejected" else None
    db.commit()
    # A listing going live or coming down changes whether its store has
    # anything to show in /catalog/stores (INT-002); don't wait out the cache.
    from app.core.cache import invalidate_catalog_stores

    invalidate_catalog_stores()
    db.refresh(service)
    return service


def set_provider_verification(
    db: Session, store_id: str, verification: str
) -> Store:
    if verification not in PROVIDER_VERIFICATIONS:
        raise _bad_request(
            f"Verification must be one of {', '.join(sorted(PROVIDER_VERIFICATIONS))}."
        )

    store = db.get(Store, store_id)
    if store is None:
        raise _not_found("Store not found.")
    store.provider_verification = verification
    # This endpoint sets the flag without a message, so clear any stale one
    # rather than leaving a vendor reading a refusal they have been moved past.
    if verification in {"verified", "pending"}:
        store.provider_rejection_reason = None
        store.provider_changes_requested = None
    db.commit()
    db.refresh(store)
    return store


def awaiting_provider_decision() -> tuple:
    """A provider who applied and has had no answer.

    Stores switched on before applications existed are `pending` with no
    `provider_applied_at`. They answered no questions, so there is nothing to
    decide, and counting them kept a queue open that nobody could clear. The
    list and both counts ask here so they always agree.
    """
    return (
        Store.offerings.any("services"),
        Store.provider_verification == "pending",
        Store.provider_applied_at.is_not(None),
    )


def list_provider_applications(
    db: Session, *, verification: str = "pending", limit: int = 100
) -> list[Store]:
    """Providers waiting on a decision, oldest ask first.

    Ordered by when they applied rather than by name, because a queue people
    are waiting in should be worked in the order they joined it.
    """

    stmt = (
        select(Store)
        .where(
            *(
                awaiting_provider_decision()
                if verification == "pending"
                else (Store.provider_verification == verification,)
            )
        )
        .order_by(Store.provider_applied_at.asc().nullslast())
        .limit(limit)
    )
    return list(db.scalars(stmt))


def decide_provider_application(
    db: Session, store_id: str, *, decision: str, reason: str | None
) -> Store:
    """Approve a provider, refuse them, or ask for one more thing.

    Three outcomes, because two were not enough. Most applications that are
    not ready are not bad -- the certificate is a photograph of a photograph,
    the portfolio is three stock images -- and refusing those is both wrong
    and expensive: the vendor reads a verdict, loses their standing while they
    retake one picture, and either argues or gives up.

    - `approve` sets `verified` and clears both messages, so a verified
      provider is never carrying an old complaint.
    - `reject` sets `unverified` rather than a terminal rejected state: the
      vendor's next move is to fix what was wrong and apply again, and a
      terminal status would make that look like an appeal.
    - `request_changes` leaves the application open at `changes_requested`
      and says what is missing. Resubmitting returns it to `pending`.

    Each path writes exactly one of the two message columns and clears the
    other, so a vendor is never shown a refusal and a request at once.
    """

    store = db.get(Store, store_id)
    if store is None:
        raise _not_found("Store not found.")

    note = (reason or "").strip() or None

    if decision == "approve":
        store.provider_verification = "verified"
        store.provider_rejection_reason = None
        store.provider_changes_requested = None
    elif decision == "reject":
        store.provider_verification = "unverified"
        store.provider_rejection_reason = note
        store.provider_changes_requested = None
    elif decision == "request_changes":
        # Deliberately not a refusal: the application stays open and the
        # vendor keeps whatever standing they had while they answer.
        store.provider_verification = "changes_requested"
        store.provider_changes_requested = note
        store.provider_rejection_reason = None
    else:
        raise _bad_request(f"Unknown decision “{decision}”.")

    store.provider_reviewed_at = datetime.now(UTC)

    db.commit()
    db.refresh(store)
    return store


def set_store_offerings(db: Session, store_id: str, offerings: list[str]) -> Store:
    """Switch products and/or services on for a store."""

    known = {"products", "services"}
    unknown = sorted(set(offerings) - known)
    if unknown:
        raise _bad_request(f"Unknown offering: {', '.join(unknown)}.")
    if not offerings:
        raise _bad_request("A store must offer something.")

    store = db.get(Store, store_id)
    if store is None:
        raise _not_found("Store not found.")
    store.offerings = offerings
    db.commit()
    db.refresh(store)
    return store


# --------------------------------------------------------------------------
# Bookings and disputes
# --------------------------------------------------------------------------

def list_bookings_for_admin(
    db: Session,
    *,
    status_filter: str | None = None,
    store_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Booking]:
    stmt = (
        select(Booking)
        .options(selectinload(Booking.addons), selectinload(Booking.service))
        .order_by(Booking.created_at.desc())
        .limit(min(limit, 200))
        .offset(max(offset, 0))
    )
    if status_filter:
        stmt = stmt.where(Booking.status == status_filter)
    if store_id:
        stmt = stmt.where(Booking.store_id == store_id)
    return list(db.scalars(stmt))


# --------------------------------------------------------------------------
# The dispute desk
#
# An administrator settling a dispute is deciding where real money goes. These
# two functions exist so they can do that from one screen: the argument, the
# evidence, and the booking it is about, rather than four tabs and a guess.
# --------------------------------------------------------------------------

def _dispute_workspace_row(dispute: BookingDispute) -> dict:
    """Flatten a case and its booking into what the desk renders.

    Assembled here rather than in the schema because the amount still held is
    the figure a resolution actually moves, and it is derived from the escrow
    state rather than stored -- the client must not be left to work it out.
    """

    booking = dispute.booking
    service = booking.service if booking is not None else None
    store = booking.store if booking is not None else None
    customer = booking.customer if booking is not None else None

    held = 0.0
    if booking is not None and booking.earnings_released_at is None:
        held = round(booking.amount_paid or 0.0, 2)

    return {
        "id": dispute.id,
        "reference": dispute.reference,
        "booking_id": dispute.booking_id,
        "raised_by_role": dispute.raised_by_role,
        "reason_code": dispute.reason_code,
        "description": dispute.description,
        "desired_outcome": dispute.desired_outcome,
        "respondent_statement": dispute.respondent_statement,
        "respondent_responded_at": dispute.respondent_responded_at,
        "status": dispute.status,
        "resolution": dispute.resolution,
        "resolution_note": dispute.resolution_note,
        "resolved_at": dispute.resolved_at,
        "created_at": dispute.created_at,
        "evidence": list(dispute.evidence or []),
        "booking_number": booking.booking_number if booking else None,
        "booking_status": booking.status if booking else None,
        "service_title": service.title if service else None,
        "store_id": store.id if store else None,
        "store_name": store.title if store else None,
        "customer_name": getattr(customer, "full_name", None) if customer else None,
        "provider_name": store.title if store else None,
        "currency": booking.currency if booking else "GHS",
        "total_amount": round(booking.total_amount or 0.0, 2) if booking else 0.0,
        "amount_paid": round(booking.amount_paid or 0.0, 2) if booking else 0.0,
        "amount_held": held,
        "scheduled_start_at": booking.scheduled_start_at if booking else None,
        "work_completed_at": booking.work_completed_at if booking else None,
        "earnings_released_at": booking.earnings_released_at if booking else None,
    }


_DISPUTE_DESK_LOAD = (
    selectinload(BookingDispute.evidence),
    selectinload(BookingDispute.booking).selectinload(Booking.service),
    selectinload(BookingDispute.booking).selectinload(Booking.store),
    selectinload(BookingDispute.booking).selectinload(Booking.customer),
)


def list_disputes_for_admin(
    db: Session,
    *,
    status_filter: str | None = "open",
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """The dispute queue.

    Open cases first and oldest first within that, because a queue people are
    waiting in should be worked in the order they joined it -- and because
    every day an open dispute sits is a day a provider's money is held and a
    customer has no answer.
    """

    stmt = (
        select(BookingDispute)
        .options(*_DISPUTE_DESK_LOAD)
        .order_by(BookingDispute.created_at.asc())
        .limit(min(limit, 200))
        .offset(max(offset, 0))
    )
    if status_filter:
        stmt = stmt.where(BookingDispute.status == status_filter)

    return [_dispute_workspace_row(dispute) for dispute in db.scalars(stmt)]


def get_dispute_for_admin(db: Session, dispute_id: uuid.UUID) -> dict:
    """One case, with everything needed to decide it."""

    dispute = db.scalar(
        select(BookingDispute)
        .where(BookingDispute.id == dispute_id)
        .options(*_DISPUTE_DESK_LOAD)
    )
    if dispute is None:
        raise _not_found("Dispute not found.")
    return _dispute_workspace_row(dispute)


def add_admin_dispute_note(
    db: Session, dispute_id: uuid.UUID, *, note: str, admin_user: User
) -> dict:
    """Record something support learned off-platform — a call, an email.

    Appended to the resolution note rather than given its own table: these are
    read as one running account of what the desk did, and a second timeline to
    cross-reference is how the useful detail gets missed.
    """

    body = (note or "").strip()
    if not body:
        raise _bad_request("Write the note before saving it.")

    dispute = db.get(BookingDispute, dispute_id)
    if dispute is None:
        raise _not_found("Dispute not found.")

    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
    entry = f"[{stamp}] {body}"
    dispute.resolution_note = (
        f"{dispute.resolution_note}\n{entry}" if dispute.resolution_note else entry
    )
    db.commit()
    return get_dispute_for_admin(db, dispute_id)


def resolve_dispute(
    db: Session,
    booking_id: uuid.UUID,
    *,
    outcome: str,
    note: str,
    admin_user: User,
) -> Booking:
    """Settle a disputed booking, in the provider's or the customer's favour.

    Two outcomes, and they mean different things to the money:

      * `completed` — the work stands. The held funds release to the
        provider through the ordinary escrow path, so the ledger entry and
        the wallet credit are identical to a customer confirmation; only the
        recorded reason differs.
      * `cancelled` — the work does not stand. The hold is *not* released;
        the funds stay in treasury for the refund process, which is the
        existing one rather than a services-specific invention.
    """

    if outcome not in ("completed", "cancelled"):
        raise _bad_request("A dispute resolves to completed or cancelled.")
    if not (note or "").strip():
        # The note is the audit trail. A resolution nobody can explain later
        # is indistinguishable from an admin reaching into the money.
        raise _bad_request("Record why the dispute was resolved this way.")

    booking = db.scalar(
        select(Booking).where(Booking.id == booking_id).with_for_update()
    )
    if booking is None:
        raise _not_found("Booking not found.")
    if booking.status != "disputed":
        raise _bad_request("This booking is not under dispute.")

    try:
        record_status_change(
            db,
            booking,
            to_status=outcome,
            actor_role="admin",
            actor_user_id=admin_user.id,
            note=note.strip(),
        )
    except BookingTransitionError as exc:
        raise _bad_request(str(exc)) from exc

    released = 0.0
    if outcome == "completed":
        released = confirm_and_release(db, booking, reason=RELEASE_ADMIN)

    # Record the outcome on the case itself, so the dispute desk shows how it
    # was settled and why rather than only that the booking moved. Bookings
    # disputed before the case record existed have nothing to settle here,
    # which is why this is conditional rather than required.
    dispute = open_dispute_for(db, booking.id)
    if dispute is not None:
        settle(
            db,
            dispute,
            resolution=outcome,
            note=note.strip(),
            resolved_by_user_id=admin_user.id,
        )

    db.commit()
    db.refresh(booking)

    if released > 0:
        notify_funds_released(db, booking, amount=released)
        db.commit()
    elif outcome == "cancelled":
        notify_booking_cancelled(db, booking, by_role="admin")
        db.commit()

    if dispute is not None:
        notify_dispute_resolved(
            db, booking, reference=dispute.reference, resolution=outcome
        )
        db.commit()

    return booking


# --------------------------------------------------------------------------
# Overview
# --------------------------------------------------------------------------

def services_marketplace_overview(db: Session, *, window_days: int = 30) -> dict:
    """Counts an operator actually acts on, not vanity totals."""

    since = datetime.now(UTC) - timedelta(days=window_days)

    def _count(stmt) -> int:
        return int(db.scalar(stmt) or 0)

    providers = _count(
        select(func.count(Store.id)).where(Store.offerings.any("services"))
    )
    awaiting_verification = _count(
        select(func.count(Store.id)).where(*awaiting_provider_decision())
    )
    pending_listings = _count(
        select(func.count(Service.id)).where(Service.status == "pending_review")
    )
    live_listings = _count(
        select(func.count(Service.id)).where(Service.status == "active")
    )
    open_disputes = _count(
        select(func.count(Booking.id)).where(Booking.status == "disputed")
    )
    awaiting_release = _count(
        select(func.count(Booking.id)).where(
            Booking.status == "completed", Booking.earnings_released_at.is_(None)
        )
    )
    # Everything collected and not yet paid out.
    #
    # This counted only `completed` bookings, so money was invisible for the
    # whole period it is most genuinely held: from the moment the customer
    # pays until the provider marks the work done. A booking sitting paid and
    # confirmed for GH₵1,200 showed the desk GH₵0.
    #
    # Keyed on the two facts that actually decide it -- something was
    # collected, and nothing has been released -- which is the same rule the
    # dispute desk uses for `amount_held`, so the two cannot disagree.
    held_amount = float(
        db.scalar(
            select(func.coalesce(func.sum(Booking.amount_paid), 0.0)).where(
                Booking.amount_paid > 0,
                Booking.earnings_released_at.is_(None),
            )
        )
        or 0.0
    )
    bookings_in_window = _count(
        select(func.count(Booking.id)).where(Booking.created_at >= since)
    )
    gross_in_window = float(
        db.scalar(
            select(func.coalesce(func.sum(Booking.amount_paid), 0.0)).where(
                Booking.created_at >= since
            )
        )
        or 0.0
    )
    commission_in_window = float(
        db.scalar(
            select(func.coalesce(func.sum(Booking.commission_amount), 0.0)).where(
                Booking.created_at >= since, Booking.payment_status == "paid"
            )
        )
        or 0.0
    )
    open_quotations = _count(
        select(func.count(ServiceQuotation.id)).where(
            ServiceQuotation.status.in_(("requested", "sent"))
        )
    )
    average_rating = db.scalar(
        select(func.avg(ServiceReview.rating)).where(ServiceReview.status == "published")
    )

    return {
        "window_days": window_days,
        "providers": providers,
        "providers_awaiting_verification": awaiting_verification,
        "listings_pending_review": pending_listings,
        "listings_live": live_listings,
        "open_disputes": open_disputes,
        "bookings_awaiting_release": awaiting_release,
        # What Odos is currently holding on behalf of providers.
        "amount_held_in_escrow": round(held_amount, 2),
        "bookings_in_window": bookings_in_window,
        "gross_collected_in_window": round(gross_in_window, 2),
        "commission_in_window": round(commission_in_window, 2),
        "open_quotations": open_quotations,
        "average_service_rating": (
            round(float(average_rating), 2) if average_rating is not None else None
        ),
    }
