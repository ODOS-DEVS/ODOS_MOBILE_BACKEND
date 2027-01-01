"""Services marketplace endpoints.

Split into three routers so the access rules are visible in the URL rather
than buried per-handler: `/services` is public reading, `/bookings` is the
signed-in customer, `/vendor/services` is the provider's own catalogue.
"""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, UploadFile, status
from sqlalchemy.orm import Session

from app.controllers.booking_payment_controller import (
    create_booking_checkout,
    verify_booking_payment_for_user,
)
from app.controllers.service_controller import (
    accept_customer_quotation,
    add_availability_exception,
    add_booking_dispute_evidence,
    add_quotation_attachments,
    add_service_images,
    assign_booking_member,
    confirm_booking_work,
    count_services,
    counter_quotation,
    create_customer_booking,
    create_provider_service,
    create_quotation_request,
    create_service_addon,
    create_service_package,
    create_service_review,
    create_team_member,
    decline_customer_quotation,
    delete_quotation_attachment,
    delete_service_addon,
    delete_service_image,
    delete_service_package,
    enable_provider_services,
    get_booking,
    get_booking_dispute,
    get_booking_hold,
    get_owned_service,
    get_public_service_detail,
    get_service_slots,
    get_working_style,
    list_availability_exceptions,
    list_availability_rules,
    list_categories,
    list_my_bookings,
    list_my_quotations,
    list_provider_bookings,
    list_provider_quotations,
    list_provider_services,
    list_provider_team,
    list_public_team,
    list_service_addons,
    list_service_images,
    list_service_packages,
    list_service_reviews,
    provider_services_state,
    quotation_for_reader,
    quote_service,
    raise_booking_dispute,
    remove_availability_exception,
    remove_team_member,
    replace_availability_rules,
    respond_to_booking_dispute,
    search_services,
    send_provider_quotation,
    set_service_status,
    set_working_style,
    submit_provider_application,
    transition_booking,
    update_provider_service,
    update_service_addon,
    update_service_package,
    update_team_member,
    withdraw_booking_dispute,
)
from app.core import idempotency
from app.core.auth import get_current_user, get_optional_current_user
from app.core.database import get_db
from app.models import User
from app.models.service import ProviderTeamMember, ServiceAddon, ServicePackage, ServiceQuotation
from app.schemas.service import (
    AvailabilityExceptionRead,
    AvailabilityExceptionWrite,
    AvailabilityRuleRead,
    AvailabilityRuleWrite,
    BookingCreate,
    BookingDetailRead,
    BookingQuoteRead,
    BookingQuoteRequest,
    BookingRead,
    BookingTransitionRequest,
    DisputeEvidenceRead,
    DisputeOpenWrite,
    DisputeRead,
    DisputeRespondWrite,
    OwnServiceRead,
    ProviderApplicationWrite,
    ProviderServicesState,
    PublicTeamMemberRead,
    QuotationAcceptWrite,
    QuotationAttachmentRead,
    QuotationOfferWrite,
    QuotationRead,
    QuotationRequestWrite,
    QuotationSendWrite,
    ServiceAddonRead,
    ServiceAddonWrite,
    ServiceCategoryRead,
    ServiceDetailRead,
    ServiceImageRead,
    ServicePackageRead,
    ServicePackageWrite,
    ServicePageRead,
    ServiceReviewPublicPageRead,
    ServiceReviewRead,
    ServiceReviewWrite,
    ServiceSortOption,
    ServiceSummaryRead,
    ServiceWrite,
    SlotRead,
    TeamMemberRead,
    TeamMemberWrite,
    WorkingStyle,
)
from app.services.service_quotation_service import can_accept

router = APIRouter(prefix="/services", tags=["services"])
bookings_router = APIRouter(prefix="/bookings", tags=["bookings"])
vendor_router = APIRouter(prefix="/vendor/services", tags=["vendor-services"])
quotations_router = APIRouter(prefix="/quotations", tags=["quotations"])


# --- Public discovery -----------------------------------------------------

@router.get("/categories", response_model=list[ServiceCategoryRead])
def get_categories(db: Session = Depends(get_db)):
    return list_categories(db)


@router.get("", response_model=list[ServiceSummaryRead])
def get_services(
    q: str | None = Query(default=None, max_length=120),
    category_id: str | None = None,
    store_id: str | None = Query(default=None, max_length=100),
    city: str | None = Query(default=None, max_length=120),
    min_price: float | None = Query(default=None, ge=0),
    max_price: float | None = Query(default=None, ge=0),
    min_rating: float | None = Query(default=None, ge=0, le=5),
    location_mode: str | None = None,
    booking_type: str | None = None,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    return search_services(
        db,
        query=q,
        category_id=category_id,
        store_id=store_id,
        city=city,
        min_price=min_price,
        max_price=max_price,
        min_rating=min_rating,
        location_mode=location_mode,
        booking_type=booking_type,
        limit=limit,
        offset=offset,
    )


@router.get("/search", response_model=ServicePageRead)
def search_services_page(
    q: str | None = Query(default=None, max_length=120),
    category_id: str | None = None,
    store_id: str | None = Query(default=None, max_length=100),
    city: str | None = Query(default=None, max_length=120),
    min_price: float | None = Query(default=None, ge=0),
    max_price: float | None = Query(default=None, ge=0),
    min_rating: float | None = Query(default=None, ge=0, le=5),
    location_mode: str | None = None,
    booking_type: str | None = None,
    sort: ServiceSortOption = ServiceSortOption.RELEVANCE,
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """Discovery: a page of listings, plus how many matched in total.

    Separate from `GET /api/services`, which returns a bare array and has
    callers in both the website and the app. Changing that shape to carry a
    total would break them, so discovery asks here instead.

    Declared above `/{service_id}` deliberately -- FastAPI matches in
    definition order and "search" would otherwise be read as a service id, the
    same trap the store-team route below documents.
    """
    filters = {
        "query": q,
        "category_id": category_id,
        "store_id": store_id,
        "city": city,
        "min_price": min_price,
        "max_price": max_price,
        "min_rating": min_rating,
        "location_mode": location_mode,
        "booking_type": booking_type,
    }
    items = search_services(db, **filters, sort=sort.value, limit=limit, offset=offset)
    total = count_services(db, **filters)
    return ServicePageRead(
        items=items,
        total=total,
        has_more=offset + len(items) < total,
    )


@router.get("/{service_id}/reviews", response_model=ServiceReviewPublicPageRead)
def get_service_reviews(
    service_id: str,
    limit: int = Query(default=10, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    current_user: User | None = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """What customers said about this listing.

    The detail page has shown "4.5 · 15 reviews" since launch with nothing
    behind it -- writing a review had an endpoint, reading them did not.
    Published rows only; anything held for moderation stays unpublished.
    """
    return list_service_reviews(
        db, service_id, limit=limit, offset=offset, viewer=current_user
    )


@router.get("/stores/{store_id}/team", response_model=list[PublicTeamMemberRead])
def get_store_team(store_id: str, db: Session = Depends(get_db)):
    """The people a provider has chosen to show.

    Declared above `/{service_id}` on purpose: FastAPI matches in definition
    order, and "stores" would otherwise be read as a service id.

    Only members the provider marked public and still active. The shape
    carries no phone number or email -- naming staff on a profile is not
    publishing their contact details, and a customer reaches the business.
    """
    return list_public_team(db, store_id)


@router.get("/{service_id}", response_model=ServiceDetailRead)
def get_service(service_id: str, db: Session = Depends(get_db)):
    return get_public_service_detail(db, service_id)


@router.get("/{service_id}/slots", response_model=list[SlotRead])
def get_slots(
    service_id: str,
    day: date,
    package_id: str | None = None,
    addon_ids: Annotated[list[str] | None, Query()] = None,
    hours: float | None = Query(default=None, gt=0, le=24),
    db: Session = Depends(get_db),
):
    return get_service_slots(
        db, service_id, day=day, package_id=package_id, addon_ids=addon_ids, hours=hours
    )


@router.post("/{service_id}/quote", response_model=BookingQuoteRead)
def post_quote(
    service_id: str,
    payload: BookingQuoteRequest,
    db: Session = Depends(get_db),
):
    """What a configuration costs. Advisory — the booking reprices on write."""
    return quote_service(db, service_id, payload)


@router.post(
    "/{service_id}/bookings",
    response_model=BookingRead,
    status_code=status.HTTP_201_CREATED,
)
def post_booking(
    service_id: str,
    payload: BookingCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return create_customer_booking(db, service_id, payload, current_user)


# --- Customer bookings ----------------------------------------------------

@bookings_router.get("", response_model=list[BookingRead])
def get_my_bookings(
    current_user: Annotated[User, Depends(get_current_user)],
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
):
    return list_my_bookings(db, current_user, status_filter=status_filter, limit=limit)


@bookings_router.get("/{booking_id}", response_model=BookingDetailRead)
def get_one_booking(
    booking_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    booking, actor_role = get_booking(db, booking_id, current_user)
    detail = BookingDetailRead.model_validate(booking)
    if actor_role == "customer":
        # The provider's cut and the platform's commission are not the
        # customer's business, and showing them invites arguments about a
        # split they are not party to.
        detail.provider_net_amount = None
        detail.commission_amount = None
    return detail


@bookings_router.post("/{booking_id}/transition", response_model=BookingRead)
def post_transition(
    booking_id: uuid.UUID,
    payload: BookingTransitionRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return transition_booking(db, booking_id, payload, current_user)


@bookings_router.post("/{booking_id}/checkout")
def post_booking_checkout(
    booking_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    request: Request,
    payment_phone: str | None = Query(default=None, max_length=20),
    callback_url: str | None = Query(default=None, max_length=500),
    db: Session = Depends(get_db),
):
    """Open a KutanaPay checkout for the full booking amount."""
    return create_booking_checkout(
        db,
        request,
        current_user,
        booking_id,
        payment_phone=payment_phone,
        callback_url=callback_url,
    )


@bookings_router.post("/payments/{reference}/verify")
def post_verify_booking_payment(
    reference: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Verify from the app's return screen. The gateway is the authority."""
    return verify_booking_payment_for_user(db, reference, current_user)


@bookings_router.post("/{booking_id}/confirm", response_model=BookingRead)
def post_confirm_work(
    booking_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Customer releases the held payment to the provider."""
    return confirm_booking_work(db, booking_id, current_user)


@bookings_router.get("/{booking_id}/hold")
def get_hold(
    booking_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """What Odos is holding on this booking, and when it releases."""
    return get_booking_hold(db, booking_id, current_user)


@bookings_router.post(
    "/{booking_id}/review",
    response_model=ServiceReviewRead,
    status_code=status.HTTP_201_CREATED,
)
def post_review(
    booking_id: uuid.UUID,
    payload: ServiceReviewWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return create_service_review(db, booking_id, payload, current_user)


# --- Disputes -------------------------------------------------------------
#
# The case around a disputed booking. Both parties use these: the server reads
# which side is asking off the booking, so there is no body field a client
# could use to act as the other party.

@bookings_router.post(
    "/{booking_id}/dispute",
    response_model=DisputeRead,
    status_code=status.HTTP_201_CREATED,
)
def post_raise_dispute(
    booking_id: uuid.UUID,
    payload: DisputeOpenWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Open a dispute against work on this booking.

    Moves the booking to `disputed`, which stops the escrow sweeper paying
    the provider while the case is open. Who may do this, and from which
    statuses, is the state machine's answer rather than this route's.
    """
    return raise_booking_dispute(db, booking_id, payload, current_user)


@bookings_router.get("/{booking_id}/dispute", response_model=DisputeRead)
def get_dispute(
    booking_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """The dispute on this booking, as either party reads it.

    Both sides see the same record, including the resolution and its
    reasoning -- a settled case that cannot be read back still feels
    arbitrary to whoever lost it.
    """
    return get_booking_dispute(db, booking_id, current_user)


@bookings_router.post("/{booking_id}/dispute/respond", response_model=DisputeRead)
def post_dispute_response(
    booking_id: uuid.UUID,
    payload: DisputeRespondWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Answer a complaint raised against your work."""
    return respond_to_booking_dispute(db, booking_id, payload, current_user)


@bookings_router.post(
    "/{booking_id}/dispute/evidence",
    response_model=list[DisputeEvidenceRead],
    status_code=status.HTTP_201_CREATED,
)
async def post_dispute_evidence(
    booking_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    files: list[UploadFile] = File(...),
    caption: Annotated[str | None, Form()] = None,
    db: Session = Depends(get_db),
):
    """File photographs or documents supporting your account of the work."""
    return await add_booking_dispute_evidence(
        db, booking_id, files, current_user, caption=caption
    )


@bookings_router.post("/{booking_id}/dispute/withdraw", response_model=DisputeRead)
def post_withdraw_dispute(
    booking_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Drop a dispute you raised.

    The booking stays `disputed` until an administrator closes it: where it
    should return to depends on where it came from, and guessing wrong either
    releases money early or strands it.
    """
    return withdraw_booking_dispute(db, booking_id, current_user)


# --- Provider catalogue ---------------------------------------------------

@vendor_router.get("/eligibility", response_model=ProviderServicesState)
def get_services_eligibility(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Whether this vendor can list services, and why not.

    Deliberately never 403s: a client needs to tell "your store has services
    switched off" apart from "the marketplace is down", and a refusal cannot
    say which.
    """
    return provider_services_state(db, current_user)


@vendor_router.post("/enable", response_model=ProviderServicesState)
def post_enable_services(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Switch services on for this vendor's own store.

    Idempotent. Approval still happens per listing -- a provider cannot set a
    service "active" -- so this only grants the ability to draft one and
    submit it for review.
    """
    return enable_provider_services(db, current_user)


@vendor_router.post("/apply", response_model=ProviderServicesState)
def post_provider_application(
    payload: ProviderApplicationWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Ask to be listed as a service provider.

    Switching services on gives a vendor a workspace; this asks for standing.
    Until it is approved they may draft listings but not submit them, which
    `set_service_status` enforces rather than trusting the client.

    Re-applying after a refusal is the expected path, not an error.
    """
    return submit_provider_application(db, payload, current_user)


@vendor_router.get("", response_model=list[ServiceSummaryRead])
def get_my_services(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_provider_services(db, current_user)


@vendor_router.post("", response_model=OwnServiceRead, status_code=status.HTTP_201_CREATED)
def post_service(
    payload: ServiceWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    # A retried create returns the listing the first attempt made (A5-R6).
    # Kept apart from `current_user`, which can't be read once a save has failed.
    seller_id = current_user.id
    earlier = idempotency.claim("vendor-service", seller_id, idempotency_key)
    if earlier:
        try:
            return get_owned_service(db, earlier, current_user)
        except Exception:
            pass
    try:
        created = create_provider_service(db, payload, current_user)
    except Exception:
        idempotency.release("vendor-service", seller_id, idempotency_key)
        raise
    idempotency.remember("vendor-service", seller_id, idempotency_key, created.id)
    return created


@vendor_router.get("/working-style", response_model=WorkingStyle)
def read_working_style(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return get_working_style(db, current_user)


@vendor_router.put("/working-style", response_model=WorkingStyle)
def put_working_style(
    payload: WorkingStyle,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return set_working_style(db, payload.works_alone, current_user)


@vendor_router.get("/{service_id}", response_model=OwnServiceRead)
def get_my_service(
    service_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """One of this provider's own listings, in full.

    The public detail route refuses anything not already live, so a provider
    had no way to read back their own draft. The list route answers with
    summaries, which omit description, payment timing and coverage -- so the
    edit form opened those blank and saved them blank, quietly wiping a
    description because someone corrected a title.
    """
    return get_owned_service(db, service_id, current_user)


@vendor_router.patch("/{service_id}", response_model=OwnServiceRead)
def patch_service(
    service_id: str,
    payload: ServiceWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_provider_service(db, service_id, payload, current_user)


@vendor_router.post("/{service_id}/status", response_model=OwnServiceRead)
def post_service_status(
    service_id: str,
    new_status: Annotated[str, Query(alias="status")],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return set_service_status(db, service_id, new_status, current_user)


@vendor_router.get(
    "/{service_id}/availability", response_model=list[AvailabilityRuleRead]
)
def get_availability(
    service_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """The service's current weekly pattern, so an editor can load before it replaces."""
    return list_availability_rules(db, service_id, current_user)


# --- Photographs of the work ---------------------------------------------
#
# The storefront card has had a 4:3 image slot since the marketplace was
# built, and nothing could fill it. For a trade, seeing the work is the
# decision -- a description is a poor substitute, and far harder to write
# than a photograph is to take.

@vendor_router.get("/{service_id}/images", response_model=list[ServiceImageRead])
def get_service_images(
    service_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_service_images(db, service_id, current_user)


@vendor_router.post(
    "/{service_id}/images",
    response_model=list[ServiceImageRead],
    status_code=status.HTTP_201_CREATED,
)
async def post_service_images(
    service_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    images: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
):
    """Add photographs to a listing.

    Appends, so adding one photo of this week's job does not drop the rest.
    Uploads run concurrently -- phone originals are large, and doing them in
    series is what put the product form over a proxy's idle timeout.
    """
    return await add_service_images(db, service_id, images, current_user)


@vendor_router.delete(
    "/{service_id}/images/{image_id}", status_code=status.HTTP_204_NO_CONTENT
)
def delete_image(
    service_id: str,
    image_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    delete_service_image(db, service_id, image_id, current_user)


# --- Packages and add-ons -------------------------------------------------
#
# The pricing engine has priced both since it was written. Until now nothing
# could create one, so a trade sold as a menu -- which here is most of them --
# had one base price and no way to say what it bought.

@vendor_router.get(
    "/{service_id}/packages", response_model=list[ServicePackageRead]
)
def get_service_packages(
    service_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_service_packages(db, service_id, current_user)


@vendor_router.post(
    "/{service_id}/packages",
    response_model=ServicePackageRead,
    status_code=status.HTTP_201_CREATED,
)
def post_service_package(
    service_id: str,
    payload: ServicePackageWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    return idempotency.create_once(
        db, ServicePackage, "vendor-service-package", current_user.id, idempotency_key,
        lambda: create_service_package(db, service_id, payload, current_user),
    )


@vendor_router.put(
    "/{service_id}/packages/{package_id}", response_model=ServicePackageRead
)
def put_service_package(
    service_id: str,
    package_id: str,
    payload: ServicePackageWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_service_package(db, service_id, package_id, payload, current_user)


@vendor_router.delete(
    "/{service_id}/packages/{package_id}", status_code=status.HTTP_204_NO_CONTENT
)
def delete_package(
    service_id: str,
    package_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Removed, or deactivated if a booking already names it.

    A package on a past booking is part of that record; deleting it would
    leave the booking describing work nobody can look up.
    """
    delete_service_package(db, service_id, package_id, current_user)


@vendor_router.get("/{service_id}/addons", response_model=list[ServiceAddonRead])
def get_service_addons(
    service_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_service_addons(db, service_id, current_user)


@vendor_router.post(
    "/{service_id}/addons",
    response_model=ServiceAddonRead,
    status_code=status.HTTP_201_CREATED,
)
def post_service_addon(
    service_id: str,
    payload: ServiceAddonWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    return idempotency.create_once(
        db, ServiceAddon, "vendor-service-addon", current_user.id, idempotency_key,
        lambda: create_service_addon(db, service_id, payload, current_user),
    )


@vendor_router.put(
    "/{service_id}/addons/{addon_id}", response_model=ServiceAddonRead
)
def put_service_addon(
    service_id: str,
    addon_id: str,
    payload: ServiceAddonWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_service_addon(db, service_id, addon_id, payload, current_user)


@vendor_router.delete(
    "/{service_id}/addons/{addon_id}", status_code=status.HTTP_204_NO_CONTENT
)
def delete_addon(
    service_id: str,
    addon_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    delete_service_addon(db, service_id, addon_id, current_user)


@vendor_router.put(
    "/{service_id}/availability", response_model=list[AvailabilityRuleRead]
)
def put_availability(
    service_id: str,
    rules: list[AvailabilityRuleWrite],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return replace_availability_rules(db, service_id, rules, current_user)


@vendor_router.post("/availability/exceptions", status_code=status.HTTP_201_CREATED)
def post_availability_exception(
    payload: AvailabilityExceptionWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    row = add_availability_exception(db, payload, current_user)
    return {"id": str(row.id), "exception_date": row.exception_date}


@vendor_router.delete(
    "/availability/exceptions/{exception_id}", status_code=status.HTTP_204_NO_CONTENT
)
def delete_availability_exception(
    exception_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    remove_availability_exception(db, exception_id, current_user)


@vendor_router.get(
    "/{service_id}/availability/exceptions", response_model=list[AvailabilityExceptionRead]
)
def get_availability_exceptions(
    service_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_availability_exceptions(db, service_id, current_user)


@vendor_router.get("/bookings/all", response_model=list[BookingRead])
def get_provider_bookings(
    current_user: Annotated[User, Depends(get_current_user)],
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    return list_provider_bookings(db, current_user, status_filter=status_filter, limit=limit)


# --- Quotations -----------------------------------------------------------
#
# The quote-first flow for work that cannot be priced from a listing. Split
# across the three routers by who acts: the customer asks and accepts, the
# provider answers.

@router.post(
    "/{service_id}/quotations",
    response_model=QuotationRead,
    status_code=status.HTTP_201_CREATED,
)
def post_quotation_request(
    service_id: str,
    payload: QuotationRequestWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    """Describe a job and ask the provider what it would cost."""
    return idempotency.create_once(
        db, ServiceQuotation, "service-quotation", current_user.id, idempotency_key,
        lambda: create_quotation_request(db, service_id, payload, current_user),
    )


def _with_acceptability(quotation, actor_role: str) -> QuotationRead:
    """Attach "can you accept this" to a row in a list.

    The rule -- nobody accepts their own offer -- depends on who is reading,
    so it cannot be a column. Computing it here keeps the client from
    re-deriving it from `actor_role` and getting it subtly different.
    """
    body = QuotationRead.model_validate(quotation)
    body.can_accept = can_accept(quotation, actor_role=actor_role)
    return body


@quotations_router.get("", response_model=list[QuotationRead])
def get_my_quotations(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    # `can_accept` is per reader, so the list has to answer it too --
    # otherwise the account page shows a live offer with no way to take it.
    return [
        _with_acceptability(q, "customer")
        for q in list_my_quotations(db, current_user)
    ]


@quotations_router.get("/{quotation_id}", response_model=QuotationRead)
def get_quotation(
    quotation_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """One request with its whole thread.

    `can_accept` is computed for the caller rather than left to the client:
    whether the live offer is yours depends on which side is asking, and a
    client deriving it from `actor_role` would be re-implementing a rule the
    server already enforces.
    """
    quotation, acceptable = quotation_for_reader(db, quotation_id, current_user)
    body = QuotationRead.model_validate(quotation)
    body.can_accept = acceptable
    return body


@quotations_router.post("/{quotation_id}/offers", response_model=QuotationRead)
def post_quotation_offer(
    quotation_id: uuid.UUID,
    payload: QuotationOfferWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Counter, from whichever side is asking.

    One endpoint for both: the server reads the role off the quotation, so
    there is no body field a client could use to offer as the other party.
    Used by the customer's request page and the provider's inbox alike.
    """
    quotation = counter_quotation(db, quotation_id, payload, current_user)
    _, acceptable = quotation_for_reader(db, quotation_id, current_user)
    body = QuotationRead.model_validate(quotation)
    body.can_accept = acceptable
    return body


@quotations_router.post(
    "/{quotation_id}/attachments",
    response_model=list[QuotationAttachmentRead],
    status_code=status.HTTP_201_CREATED,
)
async def post_quotation_attachments(
    quotation_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    files: list[UploadFile] = File(...),
    caption: Annotated[str | None, Form()] = None,
    db: Session = Depends(get_db),
):
    """Attach photographs or documents to a quotation thread.

    One endpoint for both sides, like the offers route: the server reads which
    side is asking off the quotation, so there is no body field a client could
    use to file a document as the other party.

    A brief is words about work, and a provider pricing words is guessing.
    This is how the picture of the job gets to them without the conversation
    leaving Odos for WhatsApp.
    """
    return await add_quotation_attachments(
        db, quotation_id, files, current_user, caption=caption
    )


@quotations_router.delete(
    "/{quotation_id}/attachments/{attachment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_quotation_attachment_route(
    quotation_id: uuid.UUID,
    attachment_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Remove a file you attached, while the thread is still open."""
    delete_quotation_attachment(db, quotation_id, attachment_id, current_user)


@quotations_router.post("/{quotation_id}/accept", response_model=BookingRead)
def post_accept_quotation(
    quotation_id: uuid.UUID,
    payload: QuotationAcceptWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Accept the quoted price. Raises a booking awaiting payment."""
    return accept_customer_quotation(db, quotation_id, payload, current_user)


@quotations_router.post("/{quotation_id}/decline", response_model=QuotationRead)
def post_decline_quotation(
    quotation_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return decline_customer_quotation(db, quotation_id, current_user)


@vendor_router.get("/quotations/all", response_model=list[QuotationRead])
def get_provider_quotations(
    current_user: Annotated[User, Depends(get_current_user)],
    status_filter: str | None = Query(default=None, alias="status"),
    db: Session = Depends(get_db),
):
    return [
        _with_acceptability(q, "provider")
        for q in list_provider_quotations(db, current_user, status_filter=status_filter)
    ]


@vendor_router.post("/quotations/{quotation_id}/send", response_model=QuotationRead)
def post_send_quotation(
    quotation_id: uuid.UUID,
    payload: QuotationSendWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Answer a request with a price."""
    return send_provider_quotation(db, quotation_id, payload, current_user)


# ---------------------------------------------------------------- team


@vendor_router.get("/team/members", response_model=list[TeamMemberRead])
def get_team(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_provider_team(db, current_user)


@vendor_router.post(
    "/team/members",
    response_model=TeamMemberRead,
    status_code=status.HTTP_201_CREATED,
)
def post_team_member(
    payload: TeamMemberWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    return idempotency.create_once(
        db, ProviderTeamMember, "vendor-team-member", current_user.id, idempotency_key,
        lambda: create_team_member(db, payload, current_user),
    )


@vendor_router.patch("/team/members/{member_id}", response_model=TeamMemberRead)
def patch_team_member(
    member_id: str,
    payload: TeamMemberWrite,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_team_member(db, member_id, payload, current_user)


@vendor_router.delete("/team/members/{member_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_team_member(
    member_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    remove_team_member(db, member_id, current_user)


@vendor_router.post("/bookings/{booking_id}/assignee", response_model=BookingRead)
def post_booking_assignee(
    booking_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    member_id: Annotated[str | None, Query()] = None,
    db: Session = Depends(get_db),
):
    """Say who is going. Omit `member_id` to clear the assignment."""
    return assign_booking_member(db, booking_id, member_id, current_user)
