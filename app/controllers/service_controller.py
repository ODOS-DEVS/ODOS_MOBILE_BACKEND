"""HTTP-facing logic for the services marketplace.

Authorization lives here, stated once per operation rather than per route:

  * The public may read only `active` listings belonging to a store that has
    services switched on.
  * A provider may touch only their own store's services and bookings.
  * A customer may see only their own bookings.
  * Status changes go through the state machine, which decides whether the
    caller's role may make that particular move.

Pricing, availability and lifecycle rules are not re-implemented here; this
module translates between HTTP and the engines that own them.
"""

from __future__ import annotations

import calendar
import re
import secrets
import uuid
from collections import Counter
from datetime import UTC, date, datetime

from fastapi import HTTPException, status
from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload
from starlette.concurrency import run_in_threadpool

from app.models import User
from app.models.catalog import Store
from app.models.service import (
    Booking,
    BookingAddon,
    BookingDispute,
    BookingDisputeEvidence,
    BookingStatusEvent,
    ProviderTeamMember,
    Service,
    ServiceAddon,
    ServiceAvailabilityException,
    ServiceAvailabilityRule,
    ServiceCategory,
    ServiceImage,
    ServicePackage,
    ServiceQuotation,
    ServiceQuotationAttachment,
    ServiceReview,
)
from app.schemas.service import AvailabilityRuleRead
from app.services.image_host_policy import own_picture
from app.services.media_service import (
    remove_media_file,
    save_chat_attachment_upload,
    save_image_uploads,
)
from app.services.money_text import cedis
from app.services.safety_service import block_state, blocked_by, require_can_message
from app.services.service_availability import AvailabilityError, available_slots
from app.services.service_booking_service import (
    BookingError,
    BookingRequest,
    DuplicateRequestError,
    SlotTakenError,
    commit_or_slot_taken,
    create_booking_safely,
    find_by_idempotency_key,
    is_idempotency_collision,
    record_status_change,
)
from app.services.service_booking_state import TERMINAL_STATUSES, BookingTransitionError
from app.services.service_disputes import (
    DisputeError,
    attach_evidence,
    open_dispute_for,
    raise_dispute,
    respond,
    withdraw,
)
from app.services.service_escrow import (
    EscrowError,
    confirm_and_release,
    hold_summary,
    start_hold,
)
from app.services.service_notifications import (
    notify_booking_accepted,
    notify_booking_accepted_free,
    notify_booking_cancelled,
    notify_booking_declined,
    notify_booking_requested,
    notify_dispute_raised,
    notify_dispute_response,
    notify_dispute_withdrawn,
    notify_free_booking,
    notify_funds_released,
    notify_quotation_declined,
    notify_service_review,
    notify_work_completed,
    notify_work_started,
)
from app.services.service_pricing import AddonSelection, PricingError, quote_booking
from app.services.service_quotation_service import (
    QuotationError,
    accept_quotation,
    can_accept,
    decline_quotation,
    place_offer,
    request_quotation,
    send_quotation,
)


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _not_found(detail: str = "Not found.") -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=detail)


def _forbidden(detail: str = "You do not have access to that.") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug[:120] or "service"


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------

def list_categories(db: Session, *, include_inactive: bool = False) -> list[ServiceCategory]:
    stmt = select(ServiceCategory).order_by(
        ServiceCategory.sort_order, ServiceCategory.title
    )
    if not include_inactive:
        stmt = stmt.where(ServiceCategory.is_active.is_(True))
    return list(db.scalars(stmt))


def _public_services_stmt():
    """Only live listings from stores that actually offer services.

    The store check matters: a shop can switch services off while listings
    still exist, and those must leave the catalogue immediately rather than
    waiting for someone to unpublish each one.
    """

    return (
        select(Service)
        .join(Store, Store.id == Service.store_id)
        .where(
            Service.status == "active",
            Store.is_active.is_(True),
            Store.offerings.any("services"),
        )
    )


def _service_sort_clause(sort: str | None) -> tuple:
    """How a discovery list may be ordered, as SQL.

    `relevance` is the shipped default and is deliberately not "newest": a
    directory ordered by upload date puts the least-proven listing first.
    Rating then booking count puts work people have actually been happy with
    at the top, and leaves unrated listings reachable rather than buried.
    """
    options = {
        "relevance": (Service.rating.desc().nulls_last(), Service.booking_count.desc()),
        "rating": (Service.rating.desc().nulls_last(), Service.review_count.desc()),
        "price_low": (Service.base_price.asc(), Service.rating.desc().nulls_last()),
        "price_high": (Service.base_price.desc(), Service.rating.desc().nulls_last()),
        "newest": (Service.created_at.desc(),),
        "popular": (Service.booking_count.desc(), Service.rating.desc().nulls_last()),
    }
    # An unknown value falls back rather than erroring: a stale client sending
    # a sort we have retired should still get a sensible list.
    return options.get((sort or "relevance").strip().lower(), options["relevance"])


def _filtered_services_stmt(
    *,
    query: str | None,
    category_id: str | None,
    store_id: str | None,
    city: str | None,
    min_price: float | None,
    max_price: float | None,
    min_rating: float | None,
    location_mode: str | None,
    booking_type: str | None,
):
    """Every filter, in one place.

    The page and its total have to agree about what "matching" means. Building
    the where-clause twice is how a result list says 12 and the count says 14.
    """
    stmt = _public_services_stmt()

    if query:
        pattern = f"%{query.strip()}%"
        stmt = stmt.where(
            or_(
                Service.title.ilike(pattern),
                Service.summary.ilike(pattern),
                Service.description.ilike(pattern),
                Store.title.ilike(pattern),
            )
        )
    if category_id:
        stmt = stmt.where(
            or_(Service.category_id == category_id, Service.subcategory_id == category_id)
        )
    if store_id:
        # One business's public services, for its storefront page — a shop that sells goods and
        # offers work should present both from the same profile.
        stmt = stmt.where(Service.store_id == store_id)
    if city:
        # Either the provider is based there or they travel there.
        stmt = stmt.where(
            or_(Store.city.ilike(city), Service.service_areas.any(city))
        )
    if min_price is not None:
        stmt = stmt.where(Service.base_price >= min_price)
    if max_price is not None:
        stmt = stmt.where(Service.base_price <= max_price)
    if min_rating is not None:
        stmt = stmt.where(Service.rating >= min_rating)
    if location_mode:
        stmt = stmt.where(Service.location_modes.any(location_mode))
    if booking_type:
        stmt = stmt.where(Service.booking_type == booking_type)

    return stmt


def search_services(
    db: Session,
    *,
    query: str | None = None,
    category_id: str | None = None,
    store_id: str | None = None,
    city: str | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
    min_rating: float | None = None,
    location_mode: str | None = None,
    booking_type: str | None = None,
    sort: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> list[Service]:
    """Filtering happens in SQL, not in the client."""

    # Packages too: `from_price` is the cheapest active one, and a card that
    # advertises a price the listing cannot honour is worse than no price.
    # One extra selectin for the page, not one per row.
    stmt = _filtered_services_stmt(
        query=query,
        category_id=category_id,
        store_id=store_id,
        city=city,
        min_price=min_price,
        max_price=max_price,
        min_rating=min_rating,
        location_mode=location_mode,
        booking_type=booking_type,
    ).options(
        selectinload(Service.images),
        selectinload(Service.packages),
        # The card names the provider now. Eager-loaded rather than lazy, or a
        # page of twenty listings becomes twenty-one queries.
        selectinload(Service.store),
    )

    stmt = (
        stmt.order_by(*_service_sort_clause(sort))
        .limit(min(limit, 100))
        .offset(max(offset, 0))
    )
    return list(db.scalars(stmt))


def count_services(
    db: Session,
    *,
    query: str | None = None,
    category_id: str | None = None,
    store_id: str | None = None,
    city: str | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
    min_rating: float | None = None,
    location_mode: str | None = None,
    booking_type: str | None = None,
) -> int:
    """How many listings match, ignoring the page window.

    Counts over the same statement the page is built from, with the ordering
    and eager loads stripped: a count does not need the images, and ordering a
    count is wasted work.
    """
    stmt = _filtered_services_stmt(
        query=query,
        category_id=category_id,
        store_id=store_id,
        city=city,
        min_price=min_price,
        max_price=max_price,
        min_rating=min_rating,
        location_mode=location_mode,
        booking_type=booking_type,
    )
    subquery = stmt.order_by(None).options().subquery()
    return int(db.scalar(select(func.count()).select_from(subquery)) or 0)


def get_public_service(db: Session, service_id: str) -> Service:
    service = db.scalar(
        _public_services_stmt()
        .where(or_(Service.id == service_id, Service.slug == service_id))
        .options(
            selectinload(Service.packages),
            selectinload(Service.addons),
            selectinload(Service.images),
            # The detail response carries its provider now, so the page does
            # not have to go looking for it in the product catalogue.
            selectinload(Service.store),
        )
    )
    if service is None:
        raise _not_found("That service is not available.")
    return service


def get_public_service_detail(db: Session, service_id: str) -> Service:
    """The listing plus its provider's published past work, for the detail page."""
    from app.controllers.provider_projects import published_projects_for

    service = get_public_service(db, service_id)
    service._public_projects = published_projects_for(db, service)
    # Track record across the whole business, not just this listing: a
    # provider's third service should not look brand new.
    completed = db.scalar(
        select(func.count(Booking.id)).where(
            Booking.store_id == service.store_id, Booking.status == "completed"
        )
    )
    reviews = db.scalar(
        select(func.coalesce(func.sum(Service.review_count), 0)).where(
            Service.store_id == service.store_id, Service.status == "active"
        )
    )
    service._provider_stats = {"completed_jobs": int(completed or 0), "review_count": int(reviews or 0)}
    return service


def get_service_slots(
    db: Session,
    service_id: str,
    *,
    day: date,
    package_id: str | None = None,
    addon_ids: list[str] | None = None,
    hours: float | None = None,
):
    """Bookable times for a specific configuration.

    Takes the configuration rather than just the service because duration
    depends on it — offering slots sized for the base service would hand the
    customer a time that cannot fit their Premium package plus two extras.
    """

    service = get_public_service(db, service_id)
    try:
        quote = quote_booking(
            service,
            package_id=package_id,
            # An extra taken twice is sent twice: its time counts twice too.
            addons=[AddonSelection(addon_id=a, quantity=n) for a, n in Counter(addon_ids or []).items()],
            hours=hours,
        )
    except PricingError as exc:
        raise _bad_request(str(exc)) from exc

    if quote.duration_minutes <= 0:
        return []

    try:
        return available_slots(
            db, service, day=day, duration_minutes=quote.duration_minutes
        )
    except AvailabilityError as exc:
        raise _bad_request(str(exc)) from exc


def quote_service(db: Session, service_id: str, payload) -> object:
    service = get_public_service(db, service_id)
    try:
        return quote_booking(
            service,
            package_id=str(payload.package_id) if payload.package_id else None,
            addons=[
                AddonSelection(addon_id=str(item.addon_id), quantity=item.quantity)
                for item in payload.addons
            ],
            hours=payload.hours,
        )
    except PricingError as exc:
        raise _bad_request(str(exc)) from exc


# --------------------------------------------------------------------------
# Customer bookings
# --------------------------------------------------------------------------

def _assert_provider_open(db: Session, service: Service, customer: User) -> None:
    """New work can be asked for: not on vacation, and neither side has blocked the other."""
    store = service.store
    if store.is_on_vacation:
        raise _bad_request("This provider is on vacation and isn't taking bookings right now.")
    if store.vendor_user_id is None:
        return
    state = block_state(db, customer.id, store.vendor_user_id)
    if not state.can_message:
        raise _forbidden(
            "You blocked this shop. Unblock them to ask for work."
            if state.my_block_id
            else "This provider isn't taking new work from you."
        )


def _assert_day_ahead(day: date | None) -> None:
    # Accra keeps UTC all year.
    if day is not None and day < datetime.now(UTC).date():
        raise _bad_request("Pick a day from today on.")


def create_customer_booking(
    db: Session, service_id: str, payload, current_user: User
) -> Booking:
    service = get_public_service(db, service_id)

    # One click, one booking. Checked before doing any work: a replay is the
    # same attempt arriving twice, not a second booking, and the customer
    # should get back the one they already made.
    existing = find_by_idempotency_key(
        db,
        customer_user_id=current_user.id,
        idempotency_key=payload.idempotency_key,
    )
    if existing is not None:
        return existing

    _assert_provider_open(db, service, current_user)
    _assert_day_ahead(payload.preferred_date)

    request = BookingRequest(
        service_id=service.id,
        customer_user_id=current_user.id,
        package_id=str(payload.package_id) if payload.package_id else None,
        addons=tuple(
            AddonSelection(addon_id=str(item.addon_id), quantity=item.quantity)
            for item in payload.addons
        ),
        hours=payload.hours,
        start_at=payload.start_at,
        location_mode=payload.location_mode,
        location_address=payload.location_address,
        location_city=payload.location_city,
        customer_note=payload.customer_note,
        preferred_date=payload.preferred_date,
        preferred_time_window=payload.preferred_time_window,
        idempotency_key=payload.idempotency_key,
    )

    try:
        booking = create_booking_safely(db, service, request)
    except SlotTakenError as exc:
        # 409: the request was valid, the world moved. A client can retry
        # with a different slot, which a 400 would not suggest.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except DuplicateRequestError as exc:
        # Also 409, but for the opposite reason: the slot is not gone, the
        # caller already has it pending. Retrying with another slot is not the
        # fix, so the message must not suggest one.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except IntegrityError as exc:
        # Two identical requests raced past the lookup above. The first won;
        # hand back its booking rather than reporting a failure for a
        # booking that actually exists.
        db.rollback()
        if is_idempotency_collision(exc):
            raced = find_by_idempotency_key(
                db,
                customer_user_id=current_user.id,
                idempotency_key=payload.idempotency_key,
            )
            if raced is not None:
                return raced
        raise
    except BookingError as exc:
        raise _bad_request(str(exc)) from exc

    db.commit()
    db.refresh(booking)

    # After the commit: the booking exists whether or not the push lands, and
    # a notification outage must never undo someone's booking.
    if booking.status == "pending_provider":
        notify_booking_requested(db, booking)
        db.commit()
    elif booking.status == "confirmed":
        notify_free_booking(db, booking)
        db.commit()

    return booking


def list_my_bookings(
    db: Session, current_user: User, *, status_filter: str | None = None, limit: int = 30
) -> list[Booking]:
    stmt = (
        select(Booking)
        .where(Booking.customer_user_id == current_user.id)
        .options(selectinload(Booking.addons), selectinload(Booking.service))
        .order_by(Booking.created_at.desc())
        .limit(min(limit, 100))
    )
    if status_filter:
        stmt = stmt.where(Booking.status == status_filter)
    return list(db.scalars(stmt))


def _load_booking_for(
    db: Session, booking_id: uuid.UUID, user: User, *, lock: bool = False
) -> tuple[Booking, str]:
    """Fetch a booking and work out what the caller is to it.

    `lock=True` for anything that changes the booking or moves its money
    (D22): the row is locked before the caller checks its state, so a second
    parallel request waits and then sees the first one's result instead of
    acting on the same stale state (BIZ-040, BIZ-041).
    """

    stmt = (
        select(Booking)
        .where(Booking.id == booking_id)
        .options(selectinload(Booking.addons), selectinload(Booking.service), selectinload(Booking.status_history))
    )
    if lock:
        stmt = stmt.with_for_update(of=Booking).execution_options(populate_existing=True)
    booking = db.scalar(stmt)
    if booking is None:
        raise _not_found("Booking not found.")

    # The parties first: an administrator who is also the customer (or runs the
    # store) is acting as that party, not as staff.
    if booking.customer_user_id == user.id:
        return booking, "customer"
    if booking.provider_user_id and booking.provider_user_id == user.id:
        return booking, "provider"
    # Fall back to who owns the store. `provider_user_id` is a denormalised
    # copy of `Service.vendor_user_id`, which is nullable -- any listing
    # created by a path that forgets to set it produces bookings whose
    # provider is NULL. Those bookings still appear in the provider's queue,
    # because `list_provider_bookings` scopes by `store_id`, so the two
    # questions disagreed: the owner could see a booking and then got 404 on
    # accept, decline, start and complete. Ownership of the store is the
    # authoritative answer; the column is only a shortcut.
    store = db.get(Store, booking.store_id)
    if store is not None and store.vendor_user_id and store.vendor_user_id == user.id:
        return booking, "provider"
    # Staff read access is a permission, not a role: `role == ADMIN` alone let
    # every administrator -- a support agent with no services access included --
    # read any customer's booking (SEC-001).
    if _admin_may_read_services(db, user):
        return booking, "admin"
    # Deliberately 404, not 403: confirming a booking exists to someone
    # unrelated to it leaks that it exists at all.
    raise _not_found("Booking not found.")


def _admin_may_read_services(db: Session, user: User) -> bool:
    """Whether `user` is an administrator whose RBAC grants `services.view`."""
    from app.models.user import UserRole

    if user.role != UserRole.ADMIN:
        return False
    from app.services.admin_rbac import has_permission

    return has_permission(db, user, "services.view")


def get_booking(db: Session, booking_id: uuid.UUID, current_user: User) -> tuple[Booking, str]:
    return _load_booking_for(db, booking_id, current_user)


def transition_booking(
    db: Session, booking_id: uuid.UUID, payload, current_user: User
) -> Booking:
    booking, actor_role = _load_booking_for(db, booking_id, current_user, lock=True)

    # This endpoint is for the two parties. Staff change bookings only through
    # the admin services desk (`/admin/services/bookings/{id}/resolve-dispute`),
    # which requires a reason, records it and moves the escrow correctly.
    # Before SEC-001 any administrator could use this route to make any legal
    # transition -- including `pending_payment -> confirmed`, i.e. skipping
    # payment -- with no permission check and no audit note.
    if actor_role == "admin":
        raise _forbidden(
            "Administrators change bookings from the services desk, not here."
        )

    try:
        record_status_change(
            db,
            booking,
            to_status=payload.to_status,
            actor_role=actor_role,
            actor_user_id=current_user.id,
            note=payload.note,
        )
    except SlotTakenError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except BookingTransitionError as exc:
        raise _bad_request(str(exc)) from exc

    # Completion starts the hold; it does not pay. The provider saying the
    # work is done is a claim, and releasing on that claim alone would mean
    # the escrow protected nobody. The customer confirming, or the grace
    # window elapsing, is what actually pays -- see `confirm_booking_work`.
    if booking.status == "completed" and booking.work_completed_at is None:
        start_hold(booking)

    # Accepting a request for a time already confirmed collides with
    # `ix_bookings_no_overlap`, exactly as a second insert would. The
    # constraint is doing its job -- the slot is never double-booked -- but
    # without this the provider was shown "Something went wrong on our end"
    # and had no way to learn that the time had simply gone.
    try:
        commit_or_slot_taken(db)
    except SlotTakenError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    db.refresh(booking)

    # Announced after the commit, for the same reason as above: the state
    # change is the product, the notification is the courtesy.
    _announce_transition(db, booking, actor_role=actor_role)
    db.commit()

    return booking


def _announce_transition(db: Session, booking: Booking, *, actor_role: str) -> None:
    """Tell the party who did not cause the change.

    Whoever acted already knows; notifying them back is noise, and on a
    cancellation it reads as the system blaming them for their own decision.
    """

    status_value = booking.status
    if status_value == "pending_payment":
        notify_booking_accepted(db, booking)
    elif status_value == "confirmed":
        notify_booking_accepted_free(db, booking)
    elif status_value == "in_progress":
        notify_work_started(db, booking)
    elif status_value == "declined":
        notify_booking_declined(db, booking)
    elif status_value == "completed":
        notify_work_completed(db, booking)
    elif status_value == "cancelled":
        notify_booking_cancelled(db, booking, by_role=actor_role)


# --------------------------------------------------------------------------
# Provider management
# --------------------------------------------------------------------------

def _provider_store(db: Session, user: User, store_id: str | None = None) -> Store:
    """The store this provider is acting as, with services enabled."""

    stmt = select(Store).where(Store.vendor_user_id == user.id)
    if store_id:
        stmt = stmt.where(Store.id == store_id)
    store = db.scalar(stmt)
    if store is None:
        raise _forbidden("You don't have a shop yet.")
    if not (store.offerings or []) or "services" not in (store.offerings or []):
        raise _forbidden(
            "Turn on services for your shop before publishing a service."
        )
    return store


def _owned_service(db: Session, service_id: str, user: User, *, lock: bool = False) -> Service:
    """The caller's own listing.

    `lock=True` for edits to reviewed content and status changes (D27,
    BIZ-044): they serialise on the listing row, so the review check runs
    against the status that is really there. A title edit and a pause sent
    together each read "active". The edit wrote pending_review, then the pause
    overwrote it with paused, which unpauses straight to active.
    """
    stmt = (
        select(Service)
        .where(Service.id == service_id)
        .options(selectinload(Service.packages), selectinload(Service.addons))
    )
    if lock:
        stmt = stmt.with_for_update(of=Service).execution_options(populate_existing=True)
    service = db.scalar(stmt)
    if service is None:
        raise _not_found("Service not found.")
    store = db.get(Store, service.store_id)
    if store is None or store.vendor_user_id != user.id:
        raise _not_found("Service not found.")
    return service


def _vetted_product_shop(store: Store | None, owner: User | None = None) -> bool:
    """An approved, verified product vendor (decision D7).

    Their identity, business documents and shop were already checked at intake
    and verification, so offering services needs a profile, not a second
    approval. A services-only applicant has had no such check and keeps the
    full review.
    """
    from app.models.user import VendorStatus
    from app.services.store_verification_service import is_verified

    if store is None or "products" not in (store.offerings or ["products"]):
        return False
    if not is_verified(store):
        return False
    return owner is None or getattr(owner, "vendor_status", None) == VendorStatus.APPROVED


def _provider_state(store: Store | None) -> dict:
    """One answer to "where does this vendor stand", used by every caller.

    `applied` is deliberately not the same question as `verification ==
    "pending"`. A store switched on before applications existed is pending
    with nothing behind it; telling those two apart is what stops an
    administrator staring at an empty queue row and a vendor waiting on a
    review that was never going to come.
    """

    if store is None:
        return {
            "has_store": False,
            "services_enabled": False,
            "verification": "unverified",
            "applied": False,
            "applied_at": None,
            "can_submit_listings": False,
            "rejection_reason": None,
            "changes_requested": None,
            "reviewed_at": None,
            "headline": None,
            "bio": None,
            "years_experience": None,
            "category_ids": [],
            "service_areas": [],
            "location_modes": [],
            "credentials": [],
            "portfolio_urls": [],
        }

    verification = store.provider_verification or "unverified"
    return {
        "has_store": True,
        "services_enabled": "services" in (store.offerings or []),
        "verification": verification,
        "applied": store.provider_applied_at is not None,
        "applied_at": store.provider_applied_at,
        # The gate. Drafting is always allowed; putting a listing in front of
        # the public is not, until a person has checked who this is.
        "can_submit_listings": verification == "verified",
        "profile_only": _vetted_product_shop(store),
        "rejection_reason": store.provider_rejection_reason,
        # What a reviewer asked for, when the application is open but waiting
        # on the vendor. Kept apart from a refusal so the services page can
        # say "one more thing" without it reading as "no".
        "changes_requested": store.provider_changes_requested,
        "reviewed_at": store.provider_reviewed_at,
        # The answers already on file, so the application form can pre-fill
        # rather than asking a vendor to retype what they already sent.
        "headline": store.provider_headline,
        "bio": store.provider_bio,
        "years_experience": store.provider_years_experience,
        "category_ids": list(store.provider_category_ids or []),
        "service_areas": list(store.provider_service_areas or []),
        "location_modes": list(store.provider_location_modes or []),
        "credentials": list(store.provider_credentials or []),
        "portfolio_urls": list(store.provider_portfolio_urls or []),
    }


def provider_services_state(db: Session, current_user: User) -> dict:
    """Whether this vendor can list services yet, and why not.

    Separate from `list_provider_services` because that one raises a 403 when
    services are switched off, and a client cannot tell that apart from the
    marketplace being unavailable. The website turned the 403 into "services
    aren't live on this environment", which was wrong and left the vendor with
    nowhere to go.
    """

    store = db.scalar(select(Store).where(Store.vendor_user_id == current_user.id))
    return _provider_state(store)


def enable_provider_services(db: Session, current_user: User) -> dict:
    """A vendor switching services on for their own store.

    Nothing could do this before: `offerings` was settable only by an admin,
    so a product-only shop had no route to offering work at all and the
    services page was a dead end for them.

    Switching on grants a workspace, not standing. It no longer marks the
    store `pending`: that used to put a row in the review queue with no
    application behind it, so an administrator was asked to approve a
    provider who had answered no questions. Applying is now its own act --
    see `submit_provider_application` -- and only that sets `pending`.

    Idempotent, and never moves anyone backwards.
    """

    store = db.scalar(select(Store).where(Store.vendor_user_id == current_user.id))
    if store is None:
        raise _forbidden("You don't have a shop yet.")

    offerings = list(store.offerings or [])
    if "services" not in offerings:
        store.offerings = [*offerings, "services"]
    db.commit()
    db.refresh(store)
    return _provider_state(store)


def submit_provider_application(db: Session, payload, current_user: User) -> dict:
    """The vendor asks to be listed as a service provider.

    Deliberately short, because this shop is already a vetted ODOS vendor:
    their Ghana Card and business certificate were checked at intake and
    nothing here asks for them again. What it collects is only what is new --
    which trades, how long, where they work, and evidence of the work itself.

    Re-applying after a refusal is allowed and expected: the reason is
    cleared as the new answers go in, so a vendor who fixes what was wrong
    is not arguing with a stale message.

    An already-verified provider editing their details stays verified. Being
    checked once should not have to be earned again for a corrected phone
    number, and the alternative -- dropping them to pending on every edit --
    would quietly take their listings off the public catalogue.
    """

    store = db.scalar(select(Store).where(Store.vendor_user_id == current_user.id))
    if store is None:
        raise _forbidden("You don't have a shop yet.")

    if "services" not in (store.offerings or []):
        raise _bad_request("Switch services on for your shop before applying.")

    # The trades have to be real ones. `category_ids` was written through unchecked, so an id
    # matching no category was accepted and stored -- leaving an application an administrator
    # is asked to vouch for without being able to see what trade it is for, and a provider
    # filed under a heading no shopper can browse to.
    #
    # Checked here rather than in the schema because it is the only rule in this payload that
    # needs the database.
    requested = [str(cid).strip() for cid in payload.category_ids if str(cid).strip()]
    known = db.scalars(
        select(ServiceCategory.id).where(ServiceCategory.id.in_(requested))
    ).all()
    missing = [cid for cid in requested if cid not in known]
    if missing:
        raise _bad_request(
            "Pick your trades from the list — "
            f"{len(missing)} of the {len(requested)} chosen is not a service category ODOS has."
            if len(missing) == 1
            else "Pick your trades from the list — "
            f"{len(missing)} of the {len(requested)} chosen are not service categories ODOS has."
        )

    # A reviewer who has already looked at this shop's services (refused it,
    # or asked for changes) stays in the loop: the D7 fast track is for the
    # first application only.
    never_reviewed = store.provider_reviewed_at is None

    store.provider_headline = payload.headline
    store.provider_bio = payload.bio
    store.provider_years_experience = payload.years_experience
    store.provider_category_ids = payload.category_ids
    store.provider_service_areas = payload.service_areas
    store.provider_location_modes = payload.location_modes
    store.provider_credentials = payload.credentials
    store.provider_portfolio_urls = [url for url in payload.portfolio_urls if own_picture(url)]

    store.provider_applied_at = datetime.now(UTC)
    store.provider_rejection_reason = None
    # A resubmission answers whatever was asked for, so the request goes with
    # it. Leaving it would show the vendor a demand they have already met.
    store.provider_changes_requested = None
    if (store.provider_verification or "unverified") != "verified":
        if never_reviewed and _vetted_product_shop(store, current_user):
            # D7 / INT-008: a vetted product vendor is not asked to be
            # approved twice. The profile activates services; each listing
            # still goes through moderation before it is public.
            store.provider_verification = "verified"
            store.provider_reviewed_at = datetime.now(UTC)
        else:
            store.provider_verification = "pending"

    db.commit()
    db.refresh(store)
    return _provider_state(store)


def list_provider_services(db: Session, current_user: User) -> list[Service]:
    store = _provider_store(db, current_user)
    return list(
        db.scalars(
            select(Service)
            .where(Service.store_id == store.id)
            .options(selectinload(Service.images))
            .order_by(Service.created_at.desc())
        )
    )


def _require_known_category(db: Session, category_id: str | None) -> None:
    """Refuse a category the taxonomy does not have, before the insert reaches Postgres.

    `services.category_id` carries a foreign key, so an unknown value was already impossible --
    but it failed at the DATABASE, raising IntegrityError out of `db.commit()` with nothing
    catching it. The caller got `500 Something went wrong on our end.` for a mistyped category,
    and the log carried a ForeignKeyViolation that reads like a server fault rather than a bad
    request.

    Checking first turns that into a 400 that names the problem. The constraint stays as the
    backstop it should be.
    """
    if category_id is None:
        return
    known = db.scalar(select(ServiceCategory.id).where(ServiceCategory.id == category_id))
    if not known:
        raise _bad_request(
            "Choose a service category from the list — "
            f"'{category_id}' is not one ODOS has."
        )


def create_provider_service(db: Session, payload, current_user: User) -> Service:
    store = _provider_store(db, current_user)
    _require_known_category(db, getattr(payload, "category_id", None))

    base_slug = _slugify(payload.title)
    slug = base_slug
    while db.scalar(select(Service.id).where(Service.slug == slug)):
        slug = f"{base_slug}-{secrets.randbelow(9000) + 1000}"

    service = Service(
        id=f"svc_{uuid.uuid4().hex[:20]}",
        slug=slug,
        store_id=store.id,
        vendor_user_id=current_user.id,
        # New listings are drafts. Publication is a separate, reviewable act
        # so nothing reaches the public catalogue just by being created.
        status="draft",
        **payload.model_dump(exclude_unset=False),
    )
    db.add(service)
    db.commit()
    db.refresh(service)
    return service


#: What a moderator reviews on a listing: the words a shopper reads and where
#: it is filed. Price, duration, scheduling and coverage are the provider's
#: commercial choices and, as with products (`_review_fingerprint`), changing
#: them does not cost the listing its approval.
SERVICE_REVIEW_FIELDS = (
    "title",
    "summary",
    "description",
    "category_id",
    "subcategory_id",
    "requirements_note",
    "cancellation_policy",
    # Free text shown to shoppers ("Accra", or "PAY CASH ONLY - WhatsApp ..."),
    # so reviewed like the rest (BIZ-016 round 3).
    "service_areas",
)

#: Statuses a listing reaches only through an approval.
_APPROVED_SERVICE_STATUSES = frozenset({"active", "paused"})


def _service_review_fingerprint(service: Service) -> tuple:
    def frozen(value):
        # service_areas is a list; compare it by value, not identity.
        return tuple(value) if isinstance(value, list) else value

    return tuple(frozen(getattr(service, field, None)) for field in SERVICE_REVIEW_FIELDS)


def _offer_text(obj) -> tuple:
    """The shopper-facing words on a package or add-on (D18)."""
    return (
        getattr(obj, "title", None),
        getattr(obj, "description", None),
        tuple(getattr(obj, "inclusions", None) or ()),
    )


def _return_to_review(service: Service) -> None:
    """An approved listing whose reviewed content changed goes back to review (BIZ-016).

    Editing a live listing used to publish the edit immediately, and pausing,
    editing and un-pausing skipped review altogether -- a listing approved as
    "House cleaning" could become "WhatsApp 024... to pay cash" with nobody
    looking. Same rule as products: content changes need a moderator; the
    listing is offline until one has looked.
    """
    if service.status in _APPROVED_SERVICE_STATUSES:
        service.status = "pending_review"


def update_provider_service(
    db: Session, service_id: str, payload, current_user: User
) -> Service:
    service = _owned_service(db, service_id, current_user, lock=True)
    changes = payload.model_dump(exclude_unset=True)
    if "category_id" in changes:
        _require_known_category(db, changes["category_id"])
    reviewed_before = _service_review_fingerprint(service)
    for field, value in changes.items():
        setattr(service, field, value)
    if _service_review_fingerprint(service) != reviewed_before:
        _return_to_review(service)
    db.commit()
    db.refresh(service)
    return service


def set_service_status(
    db: Session, service_id: str, new_status: str, current_user: User
) -> Service:
    """Providers may publish, pause and archive; they may not self-approve."""

    allowed = {"draft", "pending_review", "paused", "archived"}
    if new_status not in allowed:
        raise _bad_request("You cannot set that status.")

    service = _owned_service(db, service_id, current_user, lock=True)

    # Re-review means not live (D18, BIZ-016). A listing waiting on review
    # could be paused and then "un-paused", and un-pausing goes straight to
    # active, publishing the unreviewed edit. It is already offline while it
    # waits, so pausing it adds nothing; refused.
    if service.status == "pending_review" and new_status == "paused":
        raise _bad_request(
            "This listing is waiting for review, so it's already hidden from customers. "
            "It goes live once ODOS approves it."
        )
    # Review is a one-way gate (D24). "Paused" means "paused as approved": it
    # is the one status a vendor can turn straight back into active. So it
    # may only be reached from active. Reaching it from draft or archived
    # laundered unreviewed edits: pending_review -> draft -> paused -> active
    # (BIZ-016 round 3).
    if new_status == "paused" and service.status not in ("active", "paused"):
        raise _bad_request(
            "Only a live listing can be paused. Send this one for review and it "
            "goes live once ODOS approves it."
        )

    # The provider gate. Drafting and editing are always open -- a vendor
    # waiting on review should be building, not blocked -- but asking for a
    # listing to be published requires that a person has checked who this is.
    #
    # Covers un-pausing too, deliberately: that path skips review entirely,
    # so without it a provider whose verification was withdrawn could put a
    # listing back in front of customers by pausing and un-pausing it.
    if new_status == "pending_review":
        store = db.get(Store, service.store_id)
        verification = (store.provider_verification or "unverified") if store else "unverified"
        if verification != "verified":
            raise _bad_request(
                "ODOS needs to approve you as a service provider before your "
                "listings can go live. You can keep working on this as a draft."
                if verification == "pending"
                else "Apply to offer services before putting a listing in front of customers."
            )

    # Paused listings go straight back to active: they were approved once and
    # pausing is a provider's own business, not a re-review trigger. Safe now
    # that an edit to reviewed content moves a paused listing to
    # pending_review (BIZ-016) -- "paused" here means paused *as approved*.
    if new_status == "pending_review" and service.status == "paused":
        new_status = "active"

    service.status = new_status
    db.commit()
    db.refresh(service)
    return service


def get_owned_service(db: Session, service_id: str, user: User) -> Service:
    """A provider reading back their own listing, whatever its status.

    Thin wrapper over `_owned_service` so the route layer does not reach for
    a private helper, and so the eager loads the detail schema needs are
    declared in one place.
    """
    service = _owned_service(db, service_id, user)
    # Touch the collections the response model serialises, while the session
    # is still open.
    _ = service.packages, service.addons, service.images
    return service


# --------------------------------------------------------------------------
# Packages and add-ons
# --------------------------------------------------------------------------
#
# The pricing engine has always understood both -- `_package_for` and
# `_price_addons` in service_pricing.py price them, and `ServicePackageRead`
# has always returned them. Nothing could create one. A provider whose trade
# is sold as a menu, which in this market is most of them, had a single
# `base_price` and no way to say what it bought.


def _unique_child_slug(existing: list, title: str) -> str:
    """A slug unique within one service, not globally.

    Two different providers may both offer "Wash and blow-dry", and should:
    these rows are scoped to a service, so only collisions inside it matter.
    """
    base = _slugify(title)
    taken = {row.slug for row in existing}
    if base not in taken:
        return base
    for n in range(2, 100):
        candidate = f"{base}-{n}"
        if candidate not in taken:
            return candidate
    return f"{base}-{secrets.token_hex(3)}"


def list_service_packages(db: Session, service_id: str, user: User) -> list[ServicePackage]:
    service = _owned_service(db, service_id, user)
    return sorted(service.packages, key=lambda p: (p.sort_order, p.title))


def create_service_package(
    db: Session, service_id: str, payload, user: User
) -> ServicePackage:
    service = _owned_service(db, service_id, user, lock=True)
    package = ServicePackage(
        service_id=service.id,
        slug=_unique_child_slug(service.packages, payload.title),
        title=payload.title.strip(),
        description=(payload.description or "").strip() or None,
        price=payload.price,
        duration_minutes=payload.duration_minutes,
        inclusions=payload.inclusions or [],
        min_quantity=payload.min_quantity,
        is_active=payload.is_active,
        sort_order=payload.sort_order,
    )
    db.add(package)
    # Package and add-on text is shopper-facing and reviewed like the listing's
    # own (D18). Packages carried "WhatsApp 024... pay cash" onto a live page.
    _return_to_review(service)
    db.commit()
    db.refresh(package)
    return package


def update_service_package(
    db: Session, service_id: str, package_id: str, payload, user: User
) -> ServicePackage:
    service = _owned_service(db, service_id, user, lock=True)
    package = next((p for p in service.packages if str(p.id) == str(package_id)), None)
    if package is None:
        raise _not_found("Package not found.")

    text_before = _offer_text(package)
    package.title = payload.title.strip()
    package.description = (payload.description or "").strip() or None
    package.price = payload.price
    package.duration_minutes = payload.duration_minutes
    package.inclusions = payload.inclusions or []
    package.min_quantity = payload.min_quantity
    package.is_active = payload.is_active
    package.sort_order = payload.sort_order
    if _offer_text(package) != text_before:
        _return_to_review(service)
    db.commit()
    db.refresh(package)
    return package


def delete_service_package(
    db: Session, service_id: str, package_id: str, user: User
) -> None:
    """Remove a package, unless a booking already refers to it.

    A package named on a past booking is part of that record. Deleting it
    would leave the booking describing work nobody can look up, so a package
    in use is deactivated instead -- it stops being offered and stays
    readable.
    """
    service = _owned_service(db, service_id, user, lock=True)
    package = next((p for p in service.packages if str(p.id) == str(package_id)), None)
    if package is None:
        raise _not_found("Package not found.")

    in_use = db.scalar(
        select(func.count())
        .select_from(Booking)
        .where(Booking.package_id == package.id)
    )
    if in_use:
        package.is_active = False
        db.commit()
        return

    db.delete(package)
    db.commit()


def list_service_addons(db: Session, service_id: str, user: User) -> list[ServiceAddon]:
    service = _owned_service(db, service_id, user)
    return sorted(service.addons, key=lambda a: (a.sort_order, a.title))


def create_service_addon(db: Session, service_id: str, payload, user: User) -> ServiceAddon:
    service = _owned_service(db, service_id, user, lock=True)
    addon = ServiceAddon(
        service_id=service.id,
        slug=_unique_child_slug(service.addons, payload.title),
        title=payload.title.strip(),
        description=(payload.description or "").strip() or None,
        price=payload.price,
        duration_minutes=payload.duration_minutes,
        max_quantity=payload.max_quantity,
        is_active=payload.is_active,
        sort_order=payload.sort_order,
    )
    db.add(addon)
    _return_to_review(service)  # shopper-facing text, reviewed (D18)
    db.commit()
    db.refresh(addon)
    return addon


def update_service_addon(
    db: Session, service_id: str, addon_id: str, payload, user: User
) -> ServiceAddon:
    service = _owned_service(db, service_id, user, lock=True)
    addon = next((a for a in service.addons if str(a.id) == str(addon_id)), None)
    if addon is None:
        raise _not_found("Extra not found.")

    text_before = _offer_text(addon)
    addon.title = payload.title.strip()
    addon.description = (payload.description or "").strip() or None
    addon.price = payload.price
    addon.duration_minutes = payload.duration_minutes
    addon.max_quantity = payload.max_quantity
    addon.is_active = payload.is_active
    addon.sort_order = addon.sort_order if payload.sort_order is None else payload.sort_order
    if _offer_text(addon) != text_before:
        _return_to_review(service)
    db.commit()
    db.refresh(addon)
    return addon


def delete_service_addon(db: Session, service_id: str, addon_id: str, user: User) -> None:
    """Deactivated rather than deleted when a booking names it, for the same
    reason as a package: the booking's own record must stay readable."""
    service = _owned_service(db, service_id, user, lock=True)
    addon = next((a for a in service.addons if str(a.id) == str(addon_id)), None)
    if addon is None:
        raise _not_found("Extra not found.")

    in_use = db.scalar(
        select(func.count())
        .select_from(BookingAddon)
        .where(BookingAddon.addon_id == addon.id)
    )
    if in_use:
        addon.is_active = False
        db.commit()
        return

    db.delete(addon)
    db.commit()


# --------------------------------------------------------------------------
# Photographs of the work
# --------------------------------------------------------------------------
#
# `ServiceImage` has existed, with a read schema and a `4:3` slot on the
# storefront card waiting for it, since the services marketplace was built.
# Nothing ever created one -- there was no upload route and no service
# function -- so every listing in the catalogue rendered as a coloured
# initials block. For a trade, seeing the work *is* the decision.

#: Enough for a portfolio, few enough to keep one request inside a proxy's
#: idle timeout. The uploads run concurrently; see `save_image_uploads`.
MAX_SERVICE_IMAGES = 10


async def add_service_images(
    db: Session, service_id: str, uploads, user: User
) -> list[ServiceImage]:
    """Append photographs to a listing.

    Appends rather than replaces: a provider adding one photo of this week's
    job should not lose the other nine. Replacing is what the delete route is
    for.
    """
    def room_left(service: Service) -> int:
        room = MAX_SERVICE_IMAGES - len(service.images or [])
        if room <= 0:
            raise _bad_request(
                f"A listing can show {MAX_SERVICE_IMAGES} photos. Remove one to add another."
            )
        return room

    def check() -> int:
        room = room_left(_owned_service(db, service_id, user))
        db.commit()
        return room

    def save(urls: list[str]) -> list[ServiceImage]:
        service = _owned_service(db, service_id, user, lock=True)
        urls = urls[: room_left(service)]
        start = max((image.sort_order for image in service.images or []), default=-1) + 1
        # New photos are reviewed content, like a product's imagery (BIZ-016).
        _return_to_review(service)
        created = [
            ServiceImage(service_id=service.id, image_url=url, sort_order=start + offset)
            for offset, url in enumerate(urls)
        ]
        db.add_all(created)
        db.commit()
        for image in created:
            db.refresh(image)
        return created

    # Nothing is locked while the files travel, and the lock is never waited for
    # on the event loop: two uploads at once used to stop the whole API.
    room = await run_in_threadpool(check)
    urls = await save_image_uploads(list(uploads)[:room], folder="services/listings")
    if not urls:
        raise _bad_request("No photo was received.")
    return await run_in_threadpool(save, urls)


def list_service_images(db: Session, service_id: str, user: User) -> list[ServiceImage]:
    service = _owned_service(db, service_id, user)
    return sorted(service.images or [], key=lambda i: (i.sort_order, str(i.id)))


def delete_service_image(db: Session, service_id: str, image_id: str, user: User) -> None:
    """Remove a photo, and the file behind it.

    Unlike a package, an image is not referenced by any booking, so there is
    nothing to keep readable -- and leaving the file on the host after the row
    is gone is how storage bills grow without anyone noticing.
    """
    service = _owned_service(db, service_id, user)
    image = next((i for i in (service.images or []) if str(i.id) == str(image_id)), None)
    if image is None:
        raise _not_found("Photo not found.")

    if image.image_url:
        remove_media_file(image.image_url)
    db.delete(image)
    db.commit()


def list_provider_bookings(
    db: Session, current_user: User, *, status_filter: str | None = None, limit: int = 50
) -> list[Booking]:
    store = _provider_store(db, current_user)
    closed = Booking.status.in_(TERMINAL_STATUSES)
    stmt = (
        select(Booking)
        .where(Booking.store_id == store.id)
        .options(selectinload(Booking.addons), selectinload(Booking.service))
        # What is still open comes first, soonest first, so a long history never pushes
        # a new request off the end of the list.
        .order_by(
            closed.asc(),
            case((closed.is_(False), Booking.scheduled_start_at)).asc().nulls_last(),
            Booking.scheduled_start_at.desc().nulls_last(),
            Booking.created_at.desc(),
        )
        .limit(min(limit, 200))
    )
    if status_filter:
        stmt = stmt.where(Booking.status == status_filter)
    return list(db.scalars(stmt))


def get_working_style(db: Session, current_user: User) -> Store:
    return _provider_store(db, current_user)


def set_working_style(db: Session, works_alone: bool, current_user: User) -> Store:
    """One person, or a team. Bookings already made stay as they are."""
    store = _provider_store(db, current_user)
    store.works_alone = works_alone
    db.commit()
    return store


def list_availability_rules(
    db: Session, service_id: str, current_user: User
) -> list[ServiceAvailabilityRule]:
    """The current weekly pattern for one service.

    `replace_availability_rules` is a whole-week write on the premise that the client holds the
    complete picture — but nothing returned that picture, so a provider could only replace their
    hours blind. An editor opening on an empty week would wipe real availability on save.
    """

    service = _owned_service(db, service_id, current_user)
    return list(
        db.scalars(
            select(ServiceAvailabilityRule)
            .where(ServiceAvailabilityRule.service_id == service.id)
            .order_by(
                ServiceAvailabilityRule.weekday,
                ServiceAvailabilityRule.start_time,
            )
        )
    )


def replace_availability_rules(
    db: Session, service_id: str, rules, current_user: User
) -> list[AvailabilityRuleRead]:
    """Replace the weekly pattern wholesale.

    A whole-week replace rather than per-row edits: the client always holds
    the complete picture, and diffing rows invites a half-applied week where
    a provider is open on a day they closed.
    """

    by_day = sorted(rules, key=lambda rule: (rule.weekday, rule.start_time))
    for before, after in zip(by_day, by_day[1:], strict=False):
        if before.weekday == after.weekday and after.start_time < before.end_time:
            raise _bad_request(f"Two of your {calendar.day_name[after.weekday]} times overlap.")

    # Locked, or two saves at once both write a whole week.
    service = _owned_service(db, service_id, current_user, lock=True)

    db.query(ServiceAvailabilityRule).filter(
        ServiceAvailabilityRule.service_id == service.id
    ).delete(synchronize_session=False)

    created = []
    for rule in rules:
        row = ServiceAvailabilityRule(
            service_id=service.id,
            weekday=rule.weekday,
            start_time=rule.start_time,
            end_time=rule.end_time,
        )
        db.add(row)
        created.append(row)

    # Read before the commit: another save may replace these rows straight after it.
    db.flush()
    saved = [AvailabilityRuleRead.model_validate(row) for row in created]
    db.commit()
    return saved


def add_availability_exception(
    db: Session, payload, current_user: User
) -> ServiceAvailabilityException:
    store = _provider_store(db, current_user)
    if payload.service_id:
        _owned_service(db, payload.service_id, current_user)
    # One answer for a day. The unique key doesn't cover a day set for every service.
    db.execute(select(Store.id).where(Store.id == store.id).with_for_update())

    existing = db.scalar(
        select(ServiceAvailabilityException).where(
            ServiceAvailabilityException.store_id == store.id,
            ServiceAvailabilityException.service_id == payload.service_id,
            ServiceAvailabilityException.exception_date == payload.exception_date,
        )
    )
    row = existing or ServiceAvailabilityException(
        store_id=store.id,
        service_id=payload.service_id,
        exception_date=payload.exception_date,
    )
    row.is_available = payload.is_available
    row.start_time = payload.start_time
    row.end_time = payload.end_time
    row.note = payload.note
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def list_availability_exceptions(
    db: Session, service_id: str, current_user: User
) -> list[ServiceAvailabilityException]:
    """The days from today on that differ from this service's normal week,
    those set for the whole store included."""
    service = _owned_service(db, service_id, current_user)
    return list(
        db.scalars(
            select(ServiceAvailabilityException)
            .where(
                ServiceAvailabilityException.store_id == service.store_id,
                or_(
                    ServiceAvailabilityException.service_id == service.id,
                    ServiceAvailabilityException.service_id.is_(None),
                ),
                # Accra keeps UTC all year.
                ServiceAvailabilityException.exception_date >= datetime.now(UTC).date(),
            )
            .order_by(ServiceAvailabilityException.exception_date)
        ).all()
    )


def remove_availability_exception(db: Session, exception_id: uuid.UUID, current_user: User) -> None:
    store = _provider_store(db, current_user)
    row = db.get(ServiceAvailabilityException, exception_id)
    if row is None or row.store_id != store.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That day was not found.")
    db.delete(row)
    db.commit()


# --------------------------------------------------------------------------
# Reviews
# --------------------------------------------------------------------------

def recompute_service_review_metrics(db: Session, service_id: str) -> None:
    # Recompute from the table rather than nudging a running average, which
    # drifts as reviews are hidden by moderation.
    aggregate = db.execute(
        select(func.avg(ServiceReview.rating), func.count(ServiceReview.id)).where(
            ServiceReview.service_id == service_id,
            ServiceReview.status == "published",
        )
    ).one()
    service = db.get(Service, service_id)
    if service is not None:
        service.rating = float(aggregate[0]) if aggregate[0] is not None else None
        service.review_count = int(aggregate[1] or 0)


def create_service_review(
    db: Session, booking_id: uuid.UUID, payload, current_user: User
) -> ServiceReview:
    """Only the customer, only once, only after the work is done."""

    booking = db.get(Booking, booking_id, with_for_update=True)
    if booking is None or booking.customer_user_id != current_user.id:
        raise _not_found("Booking not found.")
    if booking.status != "completed":
        raise _bad_request("You can review a service once it has been completed.")

    if db.scalar(select(ServiceReview.id).where(ServiceReview.booking_id == booking.id)):
        raise _bad_request("You have already reviewed this booking.")

    review = ServiceReview(
        booking_id=booking.id,
        service_id=booking.service_id,
        store_id=booking.store_id,
        customer_user_id=current_user.id,
        rating=payload.rating,
        comment=payload.comment,
    )
    db.add(review)
    db.flush()

    recompute_service_review_metrics(db, booking.service_id)

    db.commit()
    notify_service_review(db, booking, rating=review.rating)
    db.commit()
    db.refresh(review)
    return review


def confirm_booking_work(
    db: Session, booking_id: uuid.UUID, current_user: User
) -> Booking:
    """Customer confirms the work, releasing the held funds to the provider.

    Only the customer may do this. An admin releasing a disputed booking goes
    through the admin path so the reason is recorded as such, and a provider
    can never confirm their own work -- that would make the hold decorative.
    """

    booking, actor_role = _load_booking_for(db, booking_id, current_user, lock=True)

    if actor_role != "customer":
        raise _forbidden("Only the customer can confirm the work.")

    try:
        released = confirm_and_release(db, booking)
    except EscrowError as exc:
        raise _bad_request(str(exc)) from exc

    db.commit()
    db.refresh(booking)

    if released > 0:
        notify_funds_released(db, booking, amount=released)
        db.commit()

    return booking


def get_booking_hold(db: Session, booking_id: uuid.UUID, current_user: User) -> dict:
    """What is being held on this booking, and when it releases."""

    booking, _ = _load_booking_for(db, booking_id, current_user)
    return hold_summary(booking)


# --------------------------------------------------------------------------
# Disputes
#
# The case record around a `disputed` booking. The status transition still
# goes through the state machine and the money still goes through the escrow;
# these functions own only the argument itself.
# --------------------------------------------------------------------------

def _dispute_party(db: Session, booking_id: uuid.UUID, user: User) -> tuple[Booking, str]:
    """The booking plus the caller's side, for dispute endpoints.

    Administrators are refused here rather than treated as a party: they read
    cases through the admin workspace, and letting support file a statement
    *as* the customer would put words in a claimant's mouth.
    """

    booking, actor_role = _load_booking_for(db, booking_id, user, lock=True)
    if actor_role not in ("customer", "provider"):
        raise _forbidden("Only the customer or the provider can do that.")
    return booking, actor_role


def _require_dispute(db: Session, booking: Booking) -> BookingDispute:
    dispute = open_dispute_for(db, booking.id)
    if dispute is None:
        raise _not_found("There is no open dispute on this booking.")
    return dispute


def raise_booking_dispute(
    db: Session, booking_id: uuid.UUID, payload, current_user: User
) -> BookingDispute:
    """Open a dispute, and move the booking to `disputed`.

    The transition is asked of the state machine rather than written here, so
    whether a customer may dispute at all -- and from which statuses -- stays
    one answer in one place. Today that is the customer, from `confirmed`,
    `in_progress` or `completed`.

    Both writes share a transaction. A dispute row whose booking never moved
    would hold up a payout nothing explains, and a booking stuck at `disputed`
    with no case behind it is the exact gap this feature exists to close.
    """

    booking, actor_role = _dispute_party(db, booking_id, current_user)

    if booking.earnings_released_at is not None:
        # Once the provider has been paid there is nothing left to hold, and
        # a dispute that cannot affect the money would be a false promise.
        # Refunds after release are the support process, not this one.
        raise _bad_request(
            "This payment has already been released. Contact ODOS support."
        )

    try:
        dispute = raise_dispute(
            db,
            booking,
            raised_by_user_id=current_user.id,
            raised_by_role=actor_role,
            reason_code=payload.reason_code,
            description=payload.description,
            desired_outcome=payload.desired_outcome,
        )
    except DisputeError as exc:
        raise _bad_request(str(exc)) from exc

    try:
        record_status_change(
            db,
            booking,
            to_status="disputed",
            actor_role=actor_role,
            actor_user_id=current_user.id,
            note=f"Dispute {dispute.reference}: {payload.reason_code}",
            # `metadata`, not `metadata_json`. The COLUMN is metadata_json and
            # `record_status_change` maps onto it, but its own parameter is `metadata` --
            # passing the column name raised TypeError and the whole dispute 500'd.
            metadata={"dispute_reference": dispute.reference},
        )
    except BookingTransitionError as exc:
        db.rollback()
        raise _bad_request(str(exc)) from exc

    db.commit()
    db.refresh(dispute)

    notify_dispute_raised(db, booking, reference=dispute.reference)
    db.commit()
    return dispute


def respond_to_booking_dispute(
    db: Session, booking_id: uuid.UUID, payload, current_user: User
) -> BookingDispute:
    """The provider's answer to a complaint against their work."""

    booking, actor_role = _dispute_party(db, booking_id, current_user)
    dispute = _require_dispute(db, booking)

    if actor_role == dispute.raised_by_role:
        raise _forbidden("You raised this dispute; you cannot also answer it.")

    try:
        respond(db, dispute, statement=payload.statement)
    except DisputeError as exc:
        raise _bad_request(str(exc)) from exc

    db.commit()
    db.refresh(dispute)

    notify_dispute_response(db, booking, reference=dispute.reference)
    db.commit()
    return dispute


async def add_booking_dispute_evidence(
    db: Session,
    booking_id: uuid.UUID,
    uploads,
    current_user: User,
    *,
    caption: str | None = None,
) -> list[BookingDisputeEvidence]:
    """File photographs or documents supporting your account of the work.

    Either side, and `actor_role` comes from who is asking -- a provider must
    not be able to file a photograph attributed to the customer.
    """

    def check() -> None:
        booking, _ = _dispute_party(db, booking_id, current_user)
        _require_dispute(db, booking)
        db.commit()

    def save(files: list[tuple]) -> list[BookingDisputeEvidence]:
        booking, actor_role = _dispute_party(db, booking_id, current_user)
        dispute = _require_dispute(db, booking)
        try:
            created = [
                attach_evidence(
                    db,
                    dispute,
                    uploaded_by_user_id=current_user.id,
                    actor_role=actor_role,
                    file_url=file_url,
                    file_kind=file_kind,
                    file_name=file_name,
                    caption=caption,
                )
                for file_url, file_kind, file_name in files
            ]
        except DisputeError as exc:
            db.rollback()
            raise _bad_request(str(exc)) from exc
        db.commit()
        for evidence in created:
            db.refresh(evidence)
        return created

    # As for a listing's photos: no lock while the files travel.
    await run_in_threadpool(check)
    incoming = [upload for upload in (uploads or []) if upload is not None]
    if not incoming:
        raise _bad_request("No file was received.")
    files: list[tuple] = []
    for upload in incoming:
        file = await save_chat_attachment_upload(upload, folder="services/disputes")
        if file[1] == "audio":
            raise _bad_request("Voice notes cannot be filed as evidence.")
        files.append(file)
    return await run_in_threadpool(save, files)


def get_booking_dispute(
    db: Session, booking_id: uuid.UUID, current_user: User
) -> BookingDispute:
    """The dispute on a booking, as either party reads it.

    Returns the most recent one rather than only an open one: a settled case
    is what both sides want to look at afterwards, and hiding it once resolved
    makes a resolution feel like it never happened.
    """

    booking, _ = _dispute_party(db, booking_id, current_user)

    dispute = db.scalar(
        select(BookingDispute)
        .where(BookingDispute.booking_id == booking.id)
        .options(selectinload(BookingDispute.evidence))
        .order_by(BookingDispute.created_at.desc())
        .limit(1)
    )
    if dispute is None:
        raise _not_found("There is no dispute on this booking.")
    return dispute


def withdraw_booking_dispute(
    db: Session, booking_id: uuid.UUID, current_user: User
) -> BookingDispute:
    """The claimant drops it.

    The booking is deliberately *not* moved back. Where it should return to
    depends on what it was before, and guessing wrong either releases money
    early or strands it; an administrator closes the loop. The withdrawal is
    recorded so support can see the claimant no longer wants to pursue it.
    """

    booking, actor_role = _dispute_party(db, booking_id, current_user)
    dispute = _require_dispute(db, booking)

    if actor_role != dispute.raised_by_role:
        raise _forbidden("Only the person who raised a dispute can withdraw it.")

    try:
        withdraw(db, dispute)
    except DisputeError as exc:
        raise _bad_request(str(exc)) from exc

    # Put the booking back where it was, rather than leaving it `disputed`.
    #
    # Two bugs lived here. It originally called `record_status_change(to_status=booking.status)`
    # -- asking the state machine to move a booking to the state it is already in, which
    # `can_transition` refuses -- and nothing caught the resulting error, so withdrawing
    # returned 500.
    #
    # Logging it without a transition fixed the 500 but left a worse flow: a customer who
    # raised a complaint and then thought better of it was stranded in `disputed`, needing an
    # administrator to rescue a complaint nobody was making any more -- and the booking had
    # already dropped out of the admin dispute queue, which lists OPEN disputes.
    #
    # Withdrawing is not a decision about the money, so it does not settle anything: it undoes.
    # The status to return to is the one the dispute was raised from, read back off the
    # timeline, because a dispute can start from `confirmed`, `in_progress` or `completed` and
    # guessing `completed` would silently complete work that never happened.
    previous_status = db.scalar(
        select(BookingStatusEvent.from_status)
        .where(
            BookingStatusEvent.booking_id == booking.id,
            BookingStatusEvent.to_status == "disputed",
        )
        .order_by(BookingStatusEvent.created_at.desc())
        .limit(1)
    )

    restored = False
    if previous_status and previous_status != booking.status:
        try:
            record_status_change(
                db,
                booking,
                to_status=previous_status,
                actor_role="system",
                actor_user_id=current_user.id,
                note=f"Dispute {dispute.reference} withdrawn by {actor_role}.",
                metadata={"dispute_reference": dispute.reference, "withdrawn": True},
            )
            restored = True
        except BookingTransitionError:
            # The booking moved on while the dispute was open -- an admin cancelled it, say.
            # Withdrawing should not fail because of that, and it must not 500: the dispute is
            # already marked withdrawn above, so fall through and record the timeline entry.
            restored = False

    # Completed work holds money on a grace window. The dispute stopped that clock; the
    # withdrawal restarts it, so the provider is paid on the normal timetable instead of
    # waiting on an administrator who has nothing left to decide.
    if restored and previous_status == "completed" and booking.earnings_released_at is None:
        start_hold(booking)

    if not restored:
        # Nothing reliable to return to, so record the withdrawal and leave the booking for an
        # administrator rather than guess at a status.
        db.add(
            BookingStatusEvent(
                booking_id=booking.id,
                from_status=booking.status,
                to_status=booking.status,
                actor_role=actor_role,
                actor_user_id=current_user.id,
                note=f"Dispute {dispute.reference} withdrawn by {actor_role}.",
                metadata_json={"dispute_reference": dispute.reference, "withdrawn": True},
            )
        )

    db.commit()
    notify_dispute_withdrawn(db, booking, reference=dispute.reference)
    db.commit()
    db.refresh(dispute)
    return dispute


# --------------------------------------------------------------------------
# Quotations
# --------------------------------------------------------------------------

def _load_quotation_for(
    db: Session, quotation_id: uuid.UUID, user: User, *, lock: bool = False
) -> tuple[ServiceQuotation, str]:
    """`lock=True` for anything that changes the thread, so two answers at once take turns."""
    quotation = db.get(
        ServiceQuotation, quotation_id, with_for_update=lock or None, populate_existing=lock
    )
    if quotation is None:
        raise _not_found("Quotation not found.")

    if quotation.customer_user_id == user.id:
        return quotation, "customer"

    store = db.get(Store, quotation.store_id)
    if store is not None and store.vendor_user_id == user.id:
        return quotation, "provider"

    # Read-only staff access, gated on the RBAC permission rather than the bare
    # admin role (SEC-001).
    if _admin_may_read_services(db, user):
        return quotation, "admin"

    # 404 rather than 403: confirming it exists to an unrelated party leaks
    # that this customer approached this provider.
    raise _not_found("Quotation not found.")


#: How many files one quotation thread may carry, across both sides. Generous
#: enough for a room-by-room set of photographs, bounded so a thread cannot
#: become a file dump.
MAX_QUOTATION_ATTACHMENTS = 12

#: Statuses where the price is still being worked out. Once a quotation is
#: accepted, declined or expired, the thread is a record of what was agreed
#: and nothing more should be added to it.
_OPEN_QUOTATION_STATUSES = frozenset({"requested", "sent"})


def _assert_can_write_on(db: Session, quotation: ServiceQuotation, role: str, user: User) -> None:
    """A blocked person can't reach the other side through a quote either."""
    store = db.get(Store, quotation.store_id)
    other = store.vendor_user_id if role == "customer" and store else quotation.customer_user_id
    if other is not None:
        require_can_message(db, user.id, other)


async def add_quotation_attachments(
    db: Session,
    quotation_id: uuid.UUID,
    uploads,
    current_user: User,
    *,
    caption: str | None = None,
) -> list[ServiceQuotationAttachment]:
    """Attach photographs or documents to a quotation thread.

    Either side may attach, and `actor_role` comes from who is asking rather
    than from the request body -- a customer must not be able to file a
    document as the provider.

    Closed threads are refused. An accepted quotation is the record of what
    was agreed, and letting a photograph land on it afterwards would change
    the apparent basis of a settled price.
    """

    quotation, actor_role = _load_quotation_for(db, quotation_id, current_user)

    if actor_role == "admin":
        # Admins read these threads to settle arguments; they are not a party
        # to the negotiation and filing evidence as one would misattribute it.
        raise _forbidden("Administrators cannot post to a quotation thread.")

    if quotation.status not in _OPEN_QUOTATION_STATUSES:
        raise _bad_request(
            "This quotation is closed, so files can no longer be added to it."
        )
    _assert_can_write_on(db, quotation, actor_role, current_user)

    existing = len(quotation.attachments or [])
    room = MAX_QUOTATION_ATTACHMENTS - existing
    if room <= 0:
        raise _bad_request(
            f"A quotation can carry {MAX_QUOTATION_ATTACHMENTS} files. "
            "Remove one to add another."
        )

    incoming = [upload for upload in (uploads or []) if upload is not None][:room]
    if not incoming:
        raise _bad_request("No file was received.")

    created: list[ServiceQuotationAttachment] = []
    for upload in incoming:
        file_url, file_kind, file_name = await save_chat_attachment_upload(
            upload, folder="services/quotations"
        )
        if file_kind == "audio":
            # The pipeline accepts voice notes because chat wants them. A
            # quotation thread is a written record two parties and possibly an
            # administrator read later, so audio is declined here rather than
            # stored as something nothing renders.
            raise _bad_request("Voice notes cannot be attached to a quotation.")

        attachment = ServiceQuotationAttachment(
            quotation_id=quotation.id,
            uploaded_by_user_id=current_user.id,
            actor_role=actor_role,
            file_url=file_url,
            file_kind=file_kind,
            file_name=file_name,
            caption=(caption or "").strip() or None,
        )
        db.add(attachment)
        created.append(attachment)

    db.commit()
    for attachment in created:
        db.refresh(attachment)
    return created


def delete_quotation_attachment(
    db: Session, quotation_id: uuid.UUID, attachment_id: uuid.UUID, current_user: User
) -> None:
    """Remove a file you attached.

    Only your own, and only while the thread is open: a provider deleting the
    customer's photograph of the job -- or either side quietly removing
    evidence after a price is agreed -- is exactly what this prevents.
    """

    quotation, actor_role = _load_quotation_for(db, quotation_id, current_user)

    attachment = db.get(ServiceQuotationAttachment, attachment_id)
    if attachment is None or attachment.quotation_id != quotation.id:
        raise _not_found("Attachment not found.")

    if attachment.uploaded_by_user_id != current_user.id:
        raise _forbidden("You can only remove a file you attached.")
    if quotation.status not in _OPEN_QUOTATION_STATUSES:
        raise _bad_request("This quotation is closed.")

    db.delete(attachment)
    db.commit()


def create_quotation_request(
    db: Session, service_id: str, payload, current_user: User
) -> ServiceQuotation:
    service = get_public_service(db, service_id)
    if service.store.vendor_user_id == current_user.id:
        raise _bad_request("This is your own service, so there is nobody to ask for a price.")
    _assert_provider_open(db, service, current_user)
    _assert_day_ahead(payload.preferred_date)
    try:
        quotation = request_quotation(
            db,
            service,
            customer_user_id=current_user.id,
            brief=payload.brief,
            preferred_date=payload.preferred_date,
            location_mode=payload.location_mode,
            location_city=payload.location_city,
            budget_amount=payload.budget_amount,
            package_id=payload.package_id,
        )
    except QuotationError as exc:
        raise _bad_request(str(exc)) from exc

    db.commit()
    db.refresh(quotation)
    # After the commit, like every other notice here: the request exists
    # whether or not the notice lands (INT-004).
    from app.services.service_notifications import notify_quotation_requested

    notify_quotation_requested(db, quotation)
    db.commit()
    return quotation


#: `QuotationRead` serialises both collections on every row, so a list page
#: without these is one query per quotation for the offers and another for the
#: attachments.
_QUOTATION_THREAD_LOAD = (
    selectinload(ServiceQuotation.offers),
    selectinload(ServiceQuotation.attachments),
)


def list_my_quotations(db: Session, current_user: User) -> list[ServiceQuotation]:
    return list(
        db.scalars(
            select(ServiceQuotation)
            .where(ServiceQuotation.customer_user_id == current_user.id)
            .options(*_QUOTATION_THREAD_LOAD)
            .order_by(ServiceQuotation.created_at.desc())
            .limit(100)
        )
    )


def list_provider_quotations(
    db: Session, current_user: User, *, status_filter: str | None = None
) -> list[ServiceQuotation]:
    store = _provider_store(db, current_user)
    stmt = (
        select(ServiceQuotation)
        .where(ServiceQuotation.store_id == store.id)
        .options(*_QUOTATION_THREAD_LOAD)
        .order_by(ServiceQuotation.created_at.desc())
        .limit(200)
    )
    if status_filter:
        stmt = stmt.where(ServiceQuotation.status == status_filter)
    return list(db.scalars(stmt))


def send_provider_quotation(
    db: Session, quotation_id: uuid.UUID, payload, current_user: User
) -> ServiceQuotation:
    quotation, actor_role = _load_quotation_for(db, quotation_id, current_user, lock=True)
    # Provider only. An administrator is not a party to the deal (see
    # `counter_quotation`); letting staff set the price was a SEC-001 gap.
    if actor_role != "provider":
        raise _forbidden("Only the provider can quote on this request.")
    require_can_message(db, current_user.id, quotation.customer_user_id)

    try:
        send_quotation(
            db,
            quotation,
            amount=payload.amount,
            message=payload.message,
            estimated_duration_minutes=payload.estimated_duration_minutes,
            validity_days=payload.validity_days,
            user_id=current_user.id,
        )
    except QuotationError as exc:
        raise _bad_request(str(exc)) from exc

    db.commit()
    db.refresh(quotation)
    from app.services.service_notifications import notify_quotation_offer

    notify_quotation_offer(db, quotation, from_role="provider", amount=payload.amount)
    db.commit()
    return quotation


def counter_quotation(
    db: Session, quotation_id: uuid.UUID, payload, current_user: User
) -> ServiceQuotation:
    """Put a number on the table, from whichever side is asking.

    The role comes from `_load_quotation_for`, never from the request body.
    A client that names its own side is a client that can post an offer as
    the provider.

    An administrator may read a quotation but not bid in it: they are not a
    party to the deal, and a price nobody in it proposed is not an agreement.
    """
    quotation, role = _load_quotation_for(db, quotation_id, current_user, lock=True)

    if role not in ("customer", "provider"):
        raise _forbidden("Only the customer or the provider can make an offer.")
    _assert_can_write_on(db, quotation, role, current_user)

    try:
        place_offer(
            quotation,
            actor_role=role,
            user_id=current_user.id,
            amount=payload.amount,
            message=payload.message,
            estimated_duration_minutes=payload.estimated_duration_minutes,
        )
    except QuotationError as exc:
        raise _bad_request(str(exc)) from exc

    db.commit()
    db.refresh(quotation)
    from app.services.service_notifications import notify_quotation_offer

    notify_quotation_offer(db, quotation, from_role=role, amount=payload.amount)
    db.commit()
    return quotation


def quotation_for_reader(
    db: Session, quotation_id: uuid.UUID, current_user: User
) -> tuple[ServiceQuotation, bool]:
    """One quotation plus whether *this* reader may accept the live offer.

    Returned together because the answer depends on who is asking -- nobody
    accepts their own offer -- and a client that worked it out from
    `actor_role` itself would be re-deriving a rule the server already owns.
    """
    quotation, role = _load_quotation_for(db, quotation_id, current_user)
    return quotation, can_accept(quotation, actor_role=role)


def accept_customer_quotation(
    db: Session, quotation_id: uuid.UUID, payload, current_user: User
) -> Booking:
    """Accepting raises a booking at the quoted price, awaiting payment."""

    quotation, actor_role = _load_quotation_for(db, quotation_id, current_user, lock=True)
    if actor_role not in ("customer", "provider"):
        raise _forbidden("Only the customer or the provider can accept.")

    # Either side may take what the other put up -- a provider accepting a
    # customer's counter is the ordinary end of a haggle. Neither may take
    # their own: that would turn "I'll do it for GH₵1,150" into a sale the
    # other party never agreed to.
    if not can_accept(quotation, actor_role=actor_role):
        if quotation.status == "sent" and quotation.expires_at and quotation.expires_at <= datetime.now(UTC):
            raise _bad_request("This quotation has expired. Ask for a new one.")
        raise _bad_request(
            "There is nothing of theirs to accept. Wait for their reply, or change your offer."
        )
    if payload.amount is not None and quotation.quoted_amount != payload.amount:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"The price has changed to {cedis(quotation.quoted_amount)}. Check it, then accept again.",
        )

    from sqlalchemy.exc import IntegrityError as _IntegrityError

    from app.services.service_booking_service import SLOT_TAKEN_MESSAGE, _is_slot_collision

    try:
        booking = accept_quotation(
            db,
            quotation,
            start_at=payload.start_at,
            location_address=payload.location_address,
            customer_note=payload.customer_note,
        )
        db.commit()
    except SlotTakenError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except QuotationError as exc:
        db.rollback()
        raise _bad_request(str(exc)) from exc
    except _IntegrityError as exc:
        # The time was taken between the check and the insert.
        db.rollback()
        if _is_slot_collision(exc):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SLOT_TAKEN_MESSAGE) from exc
        raise
    db.refresh(booking)
    from app.services.service_notifications import notify_quotation_accepted

    notify_quotation_accepted(db, quotation, by_role=actor_role, booking=booking)
    db.commit()
    return booking


def decline_customer_quotation(
    db: Session, quotation_id: uuid.UUID, current_user: User
) -> ServiceQuotation:
    quotation, actor_role = _load_quotation_for(db, quotation_id, current_user, lock=True)
    if actor_role not in ("customer", "provider"):
        raise _forbidden("You cannot close this quotation.")

    try:
        decline_quotation(quotation, by_provider=actor_role == "provider")
    except QuotationError as exc:
        raise _bad_request(str(exc)) from exc

    db.commit()
    notify_quotation_declined(db, quotation, by_role=actor_role)
    db.commit()
    db.refresh(quotation)
    return quotation


# ---------------------------------------------------------------- team


def _owned_team_member(db: Session, member_id: str, user: User) -> ProviderTeamMember:
    """One of this provider's own people, or a 404.

    Scoped through `_provider_store` rather than looked up by id alone: the id
    arrives from the client, and without the store check a provider could edit
    or delete a competitor's staff record by guessing a UUID.
    """
    store = _provider_store(db, user)
    member = db.scalar(
        select(ProviderTeamMember).where(
            ProviderTeamMember.id == member_id,
            ProviderTeamMember.store_id == store.id,
        )
    )
    if member is None:
        raise _not_found("That team member was not found.")
    return member


def list_provider_team(db: Session, user: User) -> list[ProviderTeamMember]:
    store = _provider_store(db, user)
    return list(
        db.scalars(
            select(ProviderTeamMember)
            .where(ProviderTeamMember.store_id == store.id)
            .order_by(
                # Inactive last: the rota is the point of the page, and people
                # who have left are history rather than choices.
                ProviderTeamMember.is_active.desc(),
                ProviderTeamMember.sort_order.asc(),
                ProviderTeamMember.full_name.asc(),
            )
        ).all()
    )


def create_team_member(db: Session, payload, user: User) -> ProviderTeamMember:
    store = _provider_store(db, user)
    member = ProviderTeamMember(
        store_id=store.id,
        full_name=payload.full_name.strip(),
        role_title=payload.role_title,
        phone_number=payload.phone_number,
        email=payload.email,
        avatar_url=own_picture(payload.avatar_url),
        specialties=payload.specialties or None,
        is_public=payload.is_public,
        is_active=payload.is_active,
        sort_order=payload.sort_order,
    )
    db.add(member)
    db.commit()
    db.refresh(member)
    return member


def update_team_member(db: Session, member_id: str, payload, user: User) -> ProviderTeamMember:
    member = _owned_team_member(db, member_id, user)
    member.full_name = payload.full_name.strip()
    member.role_title = payload.role_title
    member.phone_number = payload.phone_number
    member.email = payload.email
    member.avatar_url = own_picture(payload.avatar_url)
    member.specialties = payload.specialties or None
    member.is_public = payload.is_public
    member.is_active = payload.is_active
    member.sort_order = payload.sort_order
    db.commit()
    db.refresh(member)
    return member


def remove_team_member(db: Session, member_id: str, user: User) -> None:
    """Take someone off the team.

    A member with work against their name is deactivated rather than deleted.
    The booking's FK would survive either way -- it is ON DELETE SET NULL --
    but the answer to "who did this job" would quietly become "nobody", and
    that answer is worth keeping after someone leaves.
    """
    member = _owned_team_member(db, member_id, user)
    assigned = db.scalar(
        select(func.count(Booking.id)).where(Booking.assigned_member_id == member.id)
    )
    if assigned:
        member.is_active = False
    else:
        db.delete(member)
    db.commit()


def assign_booking_member(
    db: Session,
    booking_id: str,
    member_id: str | None,
    user: User,
) -> Booking:
    """Say who is going, or clear it.

    `member_id` of None unassigns, which is a real action: a provider who
    assigned the wrong person needs a way back to "not decided yet" without
    inventing a placeholder.
    """
    store = _provider_store(db, user)
    booking = db.scalar(
        select(Booking).where(Booking.id == booking_id, Booking.store_id == store.id)
    )
    if booking is None:
        raise _not_found("That booking was not found.")

    if member_id is None:
        booking.assigned_member_id = None
    else:
        member = db.scalar(
            select(ProviderTeamMember).where(
                ProviderTeamMember.id == member_id,
                ProviderTeamMember.store_id == store.id,
            )
        )
        if member is None:
            raise _not_found("That team member was not found.")
        if not member.is_active:
            raise _bad_request("That team member is no longer active.")
        booking.assigned_member_id = member.id

    db.commit()
    db.refresh(booking)
    return booking


def list_public_team(db: Session, store_id: str) -> list[ProviderTeamMember]:
    """The team a customer may see: active, and flagged public by the provider."""
    return list(
        db.scalars(
            select(ProviderTeamMember)
            .where(
                ProviderTeamMember.store_id == store_id,
                ProviderTeamMember.is_active.is_(True),
                ProviderTeamMember.is_public.is_(True),
            )
            .order_by(
                ProviderTeamMember.sort_order.asc(),
                ProviderTeamMember.full_name.asc(),
            )
        ).all()
    )


def list_service_reviews(
    db: Session,
    service_id: str,
    *,
    limit: int = 10,
    offset: int = 0,
    viewer: User | None = None,
) -> dict:
    """Published reviews for one listing, newest first.

    The detail page has always shown "4.5 · 15 reviews" and there was no way to
    read the fifteen: `POST /bookings/{id}/review` wrote them, `GET
    /reviews/products/{id}` served the product equivalent, and services had no
    read path at all.

    Only `published` rows. A review held for moderation is not a review the
    public has any business seeing, and the aggregate on the listing is
    maintained from the same set.

    The reviewer is named the way product reviews name them -- first name and
    an initial -- rather than in full: a service review is attached to a job at
    someone's home, and the review does not need to identify them further.
    """
    from app.controllers.review_controller import _build_user_display_name
    from app.models.service import ServiceReview
    from app.models.user import User as ReviewerUser

    service = get_public_service(db, service_id)

    base = select(ServiceReview).where(
        ServiceReview.service_id == service.id,
        ServiceReview.status == "published",
    )
    if viewer is not None:
        base = base.where(ServiceReview.customer_user_id.not_in(blocked_by(viewer.id)))
    total = int(
        db.scalar(select(func.count()).select_from(base.order_by(None).subquery())) or 0
    )
    # `ServiceReview` carries `customer_user_id` and no relationship, so the
    # reviewer is joined rather than lazily loaded -- ten reviews would
    # otherwise be ten extra queries.
    rows = list(
        db.execute(
            base.add_columns(ReviewerUser)
            .join(ReviewerUser, ReviewerUser.id == ServiceReview.customer_user_id)
            # The id tiebreak is not cosmetic: `created_at` defaults to
            # `now()`, which in Postgres is the TRANSACTION timestamp, so two
            # reviews written together tie. Ties make LIMIT/OFFSET paging
            # unstable -- a row can appear on both pages or on neither.
            .order_by(ServiceReview.created_at.desc(), ServiceReview.id.desc())
            .limit(min(limit, 50))
            .offset(max(offset, 0))
        ).all()
    )

    return {
        "items": [
            {
                "id": review.id,
                "rating": review.rating,
                "comment": review.comment,
                "provider_response": review.provider_response,
                "reviewer_name": _build_user_display_name(reviewer),
                "created_at": review.created_at,
            }
            for review, reviewer in rows
        ],
        "total": total,
        "has_more": offset + len(rows) < total,
    }
