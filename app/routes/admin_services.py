"""Admin endpoints for the services marketplace.

Feature-banded like the rest of the admin surface: catalogue work sits
behind `catalog`, money and disputes behind `finance`, provider verification
behind `vendors`. A support admin can see the marketplace without being able
to release funds.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.controllers.admin.services import (
    add_admin_dispute_note,
    create_category,
    deactivate_category,
    decide_provider_application,
    get_dispute_for_admin,
    list_all_categories,
    list_bookings_for_admin,
    list_disputes_for_admin,
    list_provider_applications,
    list_services_for_admin,
    resolve_dispute,
    services_marketplace_overview,
    set_provider_verification,
    set_service_admin_status,
    set_store_offerings,
    update_category,
)
from app.core.admin_permissions import require_admin_feature, require_permission
from app.core.database import get_db
from app.models import User
from app.schemas.service import (
    PROVIDER_VERIFICATIONS,
    AdminDisputeRead,
    BookingRead,
    ProviderApplicationDecision,
    ProviderApplicationRead,
    ServiceCategoryRead,
    ServiceCategoryWrite,
    ServiceDetailRead,
)
from app.services.service_notifications import notify_provider_application_decided

router = APIRouter(prefix="/admin/services", tags=["admin-services"])

# Was require_admin_feature("catalog") — a feature name that appeared in no
# permission band, so every route below was reachable only by a super admin and
# every other administrator got a 403. "services" is a real module in the
# permission catalogue and in the bands, which is what was intended.
RequireServicesAdmin = Annotated[User, Depends(require_admin_feature("services"))]
RequireFinanceAdmin = Annotated[User, Depends(require_admin_feature("finance"))]
RequireVendorsAdmin = Annotated[User, Depends(require_admin_feature("vendors"))]

# Action-level guards for the writes (SEC-001 follow-up). The module guards
# above answer "may this person open the services desk"; they let anyone with
# *any* services permission -- e.g. the Review & Moderation Manager, who holds
# only `services.view` -- create and delete categories, and let anyone with any
# finance permission (the Treasury Officer included) settle a dispute and move
# the held money, while the Services Manager role that the catalogue gives
# `services.resolve_disputes` to was refused. These follow the catalogue.
RequireServiceCategoriesManage = Annotated[
    User, Depends(require_permission("services.manage_categories"))
]
RequireServicesModerate = Annotated[User, Depends(require_permission("services.moderate"))]
RequireProviderDecision = Annotated[
    User, Depends(require_permission("services.approve_providers", "vendors.approve"))
]
#: Reading the dispute desk: whoever settles disputes, and finance, which
#: could read it before and still needs the held amounts for refunds.
RequireDisputeDeskRead = Annotated[
    User, Depends(require_permission("services.resolve_disputes", "finance.view_dashboard"))
]
#: Settling moves held money. Whoever the catalogue says settles disputes
#: (`services.resolve_disputes`, the Services Manager), or finance's approver
#: (`finance.approve_refunds`, the Finance Manager) -- but no longer the
#: Treasury Officer, who sends money and must not also decide it is owed.
RequireDisputeResolve = Annotated[
    User,
    Depends(require_permission("services.resolve_disputes", "finance.approve_refunds")),
]


# --- Overview -------------------------------------------------------------

@router.get("/overview")
def get_overview(
    _: RequireServicesAdmin,
    window_days: int = Query(default=30, ge=1, le=365),
    db: Session = Depends(get_db),
):
    return services_marketplace_overview(db, window_days=window_days)


# --- Categories -----------------------------------------------------------

@router.get("/categories", response_model=list[ServiceCategoryRead])
def get_categories(_: RequireServicesAdmin, db: Session = Depends(get_db)):
    return list_all_categories(db)


@router.post(
    "/categories",
    response_model=ServiceCategoryRead,
    status_code=status.HTTP_201_CREATED,
)
def post_category(
    payload: ServiceCategoryWrite,
    _: RequireServiceCategoriesManage,
    db: Session = Depends(get_db),
):
    return create_category(db, payload)


@router.patch("/categories/{category_id}", response_model=ServiceCategoryRead)
def patch_category(
    category_id: str,
    payload: ServiceCategoryWrite,
    _: RequireServiceCategoriesManage,
    db: Session = Depends(get_db),
):
    return update_category(db, category_id, payload)


@router.delete("/categories/{category_id}", response_model=ServiceCategoryRead)
def delete_category(
    category_id: str,
    _: RequireServiceCategoriesManage,
    db: Session = Depends(get_db),
):
    """Deactivates rather than deletes, so existing listings keep their home."""
    return deactivate_category(db, category_id)


# --- Listing moderation ---------------------------------------------------

@router.get("/listings", response_model=list[ServiceDetailRead])
def get_listings(
    _: RequireServicesAdmin,
    status_filter: str | None = Query(default=None, alias="status"),
    store_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    return list_services_for_admin(
        db, status_filter=status_filter, store_id=store_id, limit=limit, offset=offset
    )


@router.post("/listings/{service_id}/status", response_model=ServiceDetailRead)
def post_listing_status(
    service_id: str,
    _: RequireServicesModerate,
    new_status: Annotated[str, Query(alias="status")],
    reason: str | None = Query(default=None, max_length=500),
    db: Session = Depends(get_db),
):
    """Approve into the catalogue, reject with a reason, or suspend."""
    return set_service_admin_status(db, service_id, new_status, reason=reason)


# --- Providers ------------------------------------------------------------

@router.get("/providers/applications", response_model=list[ProviderApplicationRead])
def get_provider_applications(
    _: RequireVendorsAdmin,
    verification: Annotated[str, Query()] = "pending",
    db: Session = Depends(get_db),
):
    """The provider review queue, oldest ask first.

    Defaults to `pending` because that is the work. Pass `changes_requested`
    to see applications waiting on the vendor, or `verified`/`unverified` to
    audit decisions already made.
    """
    if verification not in PROVIDER_VERIFICATIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown verification state “{verification}”.",
        )
    return list_provider_applications(db, verification=verification)


@router.post("/providers/{store_id}/decision", response_model=ProviderApplicationRead)
def post_provider_decision(
    store_id: str,
    _: RequireProviderDecision,
    payload: ProviderApplicationDecision,
    db: Session = Depends(get_db),
):
    """Approve a provider, refuse them, or ask for one more thing.

    Distinct from the older `/verification` endpoint, which sets the flag
    directly and carries no explanation. That one stays for corrections; this
    is the one the queue uses.
    """
    store = decide_provider_application(
        db, store_id, decision=payload.resolved_decision, reason=payload.reason
    )
    notify_provider_application_decided(
        db, store, decision=payload.resolved_decision, reason=payload.reason
    )
    # create_notification_event only flushes and get_db never commits, so the
    # vendor's notice was rolled back at the end of every request (INT-005).
    # Every other service notifier is followed by a commit; this one was not.
    db.commit()
    db.refresh(store)
    return store


@router.post("/providers/{store_id}/verification")
def post_provider_verification(
    store_id: str,
    _: RequireProviderDecision,
    verification: Annotated[str, Query()],
    db: Session = Depends(get_db),
):
    store = set_provider_verification(db, store_id, verification)
    return {"store_id": store.id, "provider_verification": store.provider_verification}


@router.post("/providers/{store_id}/offerings")
def post_store_offerings(
    store_id: str,
    _: RequireProviderDecision,
    offerings: Annotated[list[str], Body(embed=True)],
    db: Session = Depends(get_db),
):
    """Switch products and/or services on for a store."""
    store = set_store_offerings(db, store_id, offerings)
    return {"store_id": store.id, "offerings": store.offerings}


# --- Bookings and disputes ------------------------------------------------

@router.get("/bookings", response_model=list[BookingRead])
def get_bookings(
    _: RequireDisputeDeskRead,
    status_filter: str | None = Query(default=None, alias="status"),
    store_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    return list_bookings_for_admin(
        db, status_filter=status_filter, store_id=store_id, limit=limit, offset=offset
    )


@router.post("/bookings/{booking_id}/resolve-dispute", response_model=BookingRead)
def post_resolve_dispute(
    booking_id: uuid.UUID,
    current_user: RequireDisputeResolve,
    outcome: Annotated[str, Query()],
    note: Annotated[str, Query(max_length=500)],
    db: Session = Depends(get_db),
):
    """Settle a dispute. `completed` releases the hold; `cancelled` keeps it
    in treasury for the existing refund process."""
    return resolve_dispute(
        db, booking_id, outcome=outcome, note=note, admin_user=current_user
    )


# --- The dispute desk -----------------------------------------------------
#
# Read by whoever settles disputes (`services.resolve_disputes`) and by
# finance; settled with `services.resolve_disputes` or `finance.approve_refunds`
# (see RequireDisputeResolve). A dispute record
# carries both sides' accounts and the amount held, which is not general
# admin reading.

@router.get("/disputes", response_model=list[AdminDisputeRead])
def get_disputes(
    _: RequireDisputeDeskRead,
    status_filter: Annotated[str | None, Query(alias="status")] = "open",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: Session = Depends(get_db),
):
    """The dispute queue, oldest first.

    Defaults to open cases because that is the work. Every day one sits is a
    day a provider's money is held and a customer has no answer.
    """
    return list_disputes_for_admin(
        db, status_filter=status_filter, limit=limit, offset=offset
    )


@router.get("/disputes/{dispute_id}", response_model=AdminDisputeRead)
def get_dispute_detail(
    dispute_id: uuid.UUID,
    _: RequireDisputeDeskRead,
    db: Session = Depends(get_db),
):
    """One case: both accounts, all evidence, and the booking it concerns."""
    return get_dispute_for_admin(db, dispute_id)


@router.post("/disputes/{dispute_id}/notes", response_model=AdminDisputeRead)
def post_dispute_note(
    dispute_id: uuid.UUID,
    admin_user: RequireDisputeResolve,
    note: Annotated[str, Body(embed=True)],
    db: Session = Depends(get_db),
):
    """Record something learned off-platform — a phone call, an email."""
    return add_admin_dispute_note(db, dispute_id, note=note, admin_user=admin_user)
