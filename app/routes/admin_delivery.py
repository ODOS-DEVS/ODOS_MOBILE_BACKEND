"""Admin delivery desk: /admin/delivery/...

Every endpoint is behind an action-level permission (require_permission), the
same boundary the rest of the admin API uses for writes:

  delivery.view             read anything here, and price a run (/zones/quote)
  delivery.assign           assign / unassign / cancel a delivery
  delivery.manage_personnel approve or reject riders, suspend or reinstate them
  delivery.manage_settings  zones & rider pay, a shop's delivery mode

The Dispatcher role holds view + assign (+ update_status): it can run the live
board but not change pay, zones or who may ride.

Lists page with `limit`/`offset` and return `{items, has_more, total}`.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.controllers import admin_delivery_controller as desk
from app.controllers import admin_trip_controller as trip_desk
from app.core.admin_permissions import require_admin_feature, require_permission
from app.core.database import get_db
from app.models import User
from app.routes.admin_list_params import AdminListParams
from app.schemas.admin_delivery import (
    AdminDeliveryPage,
    ApplicationDetail,
    ApplicationListItem,
    AssignRequest,
    ConfirmReturnRequest,
    DeliveryDetail,
    DeliveryListItem,
    DeliveryOverview,
    PayoutApproveRequest,
    PayoutPaidRequest,
    QuoteRead,
    QuoteRequest,
    ReasonRequest,
    ReportLostRequest,
    RescueRequest,
    ResetCodeRequest,
    RiderAlertItem,
    RiderCandidates,
    RiderDetail,
    RiderListItem,
    RiderPayoutItem,
    TripBoard,
    TripPayDecision,
    VendorFleetItem,
    VendorFleetUpdate,
    ZoneCreate,
    ZoneRead,
    ZoneUpdate,
)

router = APIRouter(prefix="/admin/delivery", tags=["admin-delivery"])

CanView = Annotated[User, Depends(require_permission("delivery.view"))]
CanAssign = Annotated[User, Depends(require_permission("delivery.assign"))]
CanManageRiders = Annotated[User, Depends(require_permission("delivery.manage_personnel"))]
CanManageSettings = Annotated[User, Depends(require_permission("delivery.manage_settings"))]
CanViewProof = Annotated[User, Depends(require_permission("delivery.view_proof"))]
# Rider payouts use the vendor payout flow's permissions exactly: reaching the
# payouts area (the list), deciding (payouts.approve), paying (payouts.process).
CanSeePayouts = Annotated[User, Depends(require_admin_feature("payouts"))]
CanApprovePayouts = Annotated[User, Depends(require_permission("payouts.approve"))]
CanProcessPayouts = Annotated[User, Depends(require_permission("payouts.process"))]
DB = Annotated[Session, Depends(get_db)]


def _stream(body: bytes, content_type: str, filename: str) -> Response:
    # Attachment + no-store, like the business certificate stream: a
    # user-supplied file rendered inline on our origin is an XSS surface, and
    # a cached copy outlives the permission check.
    return Response(
        content=body,
        media_type=content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# --- Overview ---------------------------------------------------------------


@router.get("/overview", response_model=DeliveryOverview)
def get_overview(_: CanView, db: DB):
    return desk.delivery_overview(db)


# --- Deliveries ---------------------------------------------------------------


@router.get("/deliveries", response_model=AdminDeliveryPage[DeliveryListItem])
def get_deliveries(
    _: CanView,
    db: DB,
    page: AdminListParams,
    status: str | None = Query(default=None, max_length=40),
    fleet: Literal["odos", "vendor"] | None = None,
    vendor_id: str | None = Query(default=None, max_length=50),
    courier_id: uuid.UUID | None = None,
    zone_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    q: str | None = Query(default=None, max_length=120),
):
    limit, offset = page
    return desk.list_deliveries(
        db,
        limit=limit,
        offset=offset,
        status_=status,
        fleet=fleet,
        vendor_id=vendor_id,
        courier_id=courier_id,
        zone_id=zone_id,
        date_from=date_from,
        date_to=date_to,
        q=q,
    )


@router.get("/deliveries/{delivery_id}", response_model=DeliveryDetail)
def get_delivery(delivery_id: uuid.UUID, admin: CanView, db: DB):
    return desk.delivery_detail(db, admin, delivery_id)


@router.post("/deliveries/{delivery_id}/assign", response_model=DeliveryDetail)
def post_assign(delivery_id: uuid.UUID, payload: AssignRequest, admin: CanAssign, db: DB):
    return desk.assign(db, admin, delivery_id, payload.courier_id, payload.note)


@router.get("/deliveries/{delivery_id}/candidates", response_model=RiderCandidates)
def get_candidates(delivery_id: uuid.UUID, _: CanAssign, db: DB):
    """Free riders for this delivery, the one who would reach the shop soonest first."""
    return desk.rider_candidates(db, delivery_id)


@router.post("/deliveries/{delivery_id}/report-lost", response_model=DeliveryDetail)
def post_report_lost(delivery_id: uuid.UUID, payload: ReportLostRequest, admin: CanManageRiders, db: DB):
    """The package isn't coming back: refund the shopper, pay the rider nothing."""
    return desk.report_lost(db, admin, delivery_id, payload.reason, suspend=payload.suspend_rider, pay_shop=payload.pay_shop)


@router.post("/deliveries/{delivery_id}/trip-pay", response_model=DeliveryDetail)
def post_trip_pay(delivery_id: uuid.UUID, payload: TripPayDecision, admin: CanManageRiders, db: DB):
    """Decide a failed trip's pay when the rider's phone wasn't seen at the address."""
    return desk.decide_trip_pay(db, admin, delivery_id, pay=payload.pay, note=payload.note)


@router.post("/deliveries/{delivery_id}/unassign", response_model=DeliveryDetail)
def post_unassign(delivery_id: uuid.UUID, payload: ReasonRequest, admin: CanAssign, db: DB):
    return desk.unassign(db, admin, delivery_id, payload.reason)


@router.post("/deliveries/{delivery_id}/cancel", response_model=DeliveryDetail)
def post_cancel(delivery_id: uuid.UUID, payload: ReasonRequest, admin: CanAssign, db: DB):
    return desk.cancel(db, admin, delivery_id, payload.reason)


@router.post("/deliveries/{delivery_id}/confirm-return", response_model=DeliveryDetail)
def post_confirm_return(
    delivery_id: uuid.UUID,
    admin: CanAssign,
    db: DB,
    payload: ConfirmReturnRequest,
):
    """The package is back at the shop, for a shop that can't confirm it."""
    return desk.confirm_return(db, admin, delivery_id, payload.note)


@router.post("/deliveries/{delivery_id}/reset-code", response_model=DeliveryDetail)
def post_reset_code(delivery_id: uuid.UUID, payload: ResetCodeRequest, admin: CanAssign, db: DB):
    """Issue a new pickup or drop-off code (after a lock, or a lost code). The
    holder -- the shop or the shopper -- is told; the rider never sees it."""
    return desk.reset_code(db, admin, delivery_id, payload.which)


@router.get("/deliveries/{delivery_id}/dropoff-photo")
async def get_dropoff_photo(delivery_id: uuid.UUID, admin: CanViewProof, db: DB):
    body, content_type = await desk.dropoff_photo(db, admin, delivery_id)
    return _stream(body, content_type, f"dropoff-{delivery_id}")


# --- Riders -------------------------------------------------------------------


@router.get("/riders", response_model=AdminDeliveryPage[RiderListItem])
def get_riders(
    _: CanView,
    db: DB,
    page: AdminListParams,
    fleet: Literal["odos", "vendor"] | None = None,
    status: Literal["active", "suspended"] | None = None,
    online: bool | None = None,
    vendor_id: str | None = Query(default=None, max_length=50),
    q: str | None = Query(default=None, max_length=120),
):
    limit, offset = page
    return desk.list_riders(
        db,
        limit=limit,
        offset=offset,
        fleet=fleet,
        status_=status,
        online=online,
        vendor_id=vendor_id,
        q=q,
    )


@router.get("/riders/{courier_id}", response_model=RiderDetail)
def get_rider(courier_id: uuid.UUID, _: CanView, db: DB):
    return desk.rider_detail(db, courier_id)


@router.post("/riders/{courier_id}/suspend", response_model=RiderDetail)
def post_suspend_rider(
    courier_id: uuid.UUID, payload: ReasonRequest, admin: CanManageRiders, db: DB
):
    return desk.suspend_rider(db, admin, courier_id, payload.reason)


@router.post("/riders/{courier_id}/reinstate", response_model=RiderDetail)
def post_reinstate_rider(courier_id: uuid.UUID, admin: CanManageRiders, db: DB):
    return desk.reinstate_rider(db, admin, courier_id)


# --- Applications ---------------------------------------------------------------


@router.get("/applications", response_model=AdminDeliveryPage[ApplicationListItem])
def get_applications(
    _: CanView,
    db: DB,
    page: AdminListParams,
    status: Literal["pending", "approved", "rejected"] = "pending",
    q: str | None = Query(default=None, max_length=120),
):
    limit, offset = page
    return desk.list_applications(db, limit=limit, offset=offset, status_=status, q=q)


@router.get("/applications/{application_id}", response_model=ApplicationDetail)
def get_application(application_id: uuid.UUID, admin: CanView, db: DB):
    return desk.application_detail(db, admin, application_id)


@router.get("/applications/{application_id}/documents/{kind}")
async def get_application_document(
    application_id: uuid.UUID,
    kind: Literal["id_front", "id_back", "licence", "vehicle", "selfie"],
    admin: CanManageRiders,
    db: DB,
):
    """Stream one of the applicant's private documents (never a URL)."""
    body, content_type = await desk.application_document(db, admin, application_id, kind)
    return _stream(body, content_type, f"{kind}-{application_id}")


@router.post("/applications/{application_id}/approve", response_model=ApplicationDetail)
def post_approve_application(application_id: uuid.UUID, admin: CanManageRiders, db: DB):
    return desk.approve(db, admin, application_id)


@router.post("/applications/{application_id}/reject", response_model=ApplicationDetail)
def post_reject_application(
    application_id: uuid.UUID, payload: ReasonRequest, admin: CanManageRiders, db: DB
):
    return desk.reject(db, admin, application_id, payload.reason)


# --- Vendor fleets ----------------------------------------------------------------


@router.get("/vendors", response_model=AdminDeliveryPage[VendorFleetItem])
def get_vendor_fleets(
    _: CanView,
    db: DB,
    page: AdminListParams,
    mode: Literal["own", "odos", "hybrid"] | None = None,
    q: str | None = Query(default=None, max_length=120),
):
    limit, offset = page
    return desk.list_vendor_fleets(db, limit=limit, offset=offset, mode=mode, q=q)


@router.patch("/vendors/{store_id}", response_model=VendorFleetItem)
def patch_vendor_fleet(
    store_id: str, payload: VendorFleetUpdate, admin: CanManageSettings, db: DB
):
    return desk.update_vendor_fleet(db, admin, store_id, payload)


# --- Zones & pricing ----------------------------------------------------------------


@router.get("/zones", response_model=list[ZoneRead])
def get_zones(_: CanView, db: DB):
    return desk.list_zones(db)


# Declared before /zones/{zone_id} routes so "quote" is never read as an id.
@router.post("/zones/quote", response_model=QuoteRead)
def post_zone_quote(payload: QuoteRequest, _: CanView, db: DB):
    return desk.zone_quote(db, payload)


@router.post("/zones", response_model=ZoneRead, status_code=201)
def post_zone(payload: ZoneCreate, admin: CanManageSettings, db: DB):
    return desk.create_zone(db, admin, payload)


@router.patch("/zones/{zone_id}", response_model=ZoneRead)
def patch_zone(zone_id: uuid.UUID, payload: ZoneUpdate, admin: CanManageSettings, db: DB):
    return desk.update_zone(db, admin, zone_id, payload)


@router.delete("/zones/{zone_id}", response_model=ZoneRead)
def delete_zone(zone_id: uuid.UUID, admin: CanManageSettings, db: DB):
    """Deactivates; never deletes (deliveries keep pointing at their zone)."""
    return desk.deactivate_zone(db, admin, zone_id)


# --- Rider payouts ------------------------------------------------------------------


@router.get("/payouts", response_model=AdminDeliveryPage[RiderPayoutItem])
def get_rider_payouts(
    admin: CanSeePayouts,
    db: DB,
    page: AdminListParams,
    status: Literal["pending", "approved", "paid", "rejected"] | None = None,
):
    from app.services.courier_wallet_service import admin_list_payouts

    limit, offset = page
    return admin_list_payouts(db, admin, status_=status, limit=limit, offset=offset)


@router.post("/payouts/{request_id}/approve", response_model=RiderPayoutItem)
def post_approve_rider_payout(
    request_id: uuid.UUID,
    admin: CanApprovePayouts,
    db: DB,
    payload: PayoutApproveRequest | None = None,
):
    from app.services.courier_wallet_service import admin_approve

    return admin_approve(db, admin, request_id, payload.note if payload else None)


@router.post("/payouts/{request_id}/reject", response_model=RiderPayoutItem)
def post_reject_rider_payout(
    request_id: uuid.UUID, payload: ReasonRequest, admin: CanApprovePayouts, db: DB
):
    """Decline and return the held amount to the rider's wallet."""
    from app.services.courier_wallet_service import admin_reject

    return admin_reject(db, admin, request_id, payload.reason)


@router.post("/payouts/{request_id}/mark-paid", response_model=RiderPayoutItem)
def post_mark_rider_payout_paid(
    request_id: uuid.UUID, payload: PayoutPaidRequest, admin: CanProcessPayouts, db: DB
):
    """Record a MoMo payout sent by hand (no automatic transfer for riders)."""
    from app.services.courier_wallet_service import admin_mark_paid

    return admin_mark_paid(db, admin, request_id, payload.reference)


# --- Trips, riders' days and riders in trouble --------------------------------


@router.get("/trips", response_model=TripBoard)
def get_trips(_: CanView, db: DB):
    return trip_desk.trip_board(db)


@router.get("/alerts", response_model=list[RiderAlertItem])
def get_rider_alerts(_: CanView, db: DB):
    return trip_desk.rider_alerts(db)


@router.post("/alerts/{alert_id}/rescue", response_model=RiderAlertItem)
def post_rescue(alert_id: uuid.UUID, payload: RescueRequest, admin: CanAssign, db: DB):
    """Send another rider to take over from one who broke down."""
    return trip_desk.rescue(db, admin, alert_id, payload.courier_id)


@router.post("/alerts/{alert_id}/close", response_model=RiderAlertItem)
def post_close_alert(alert_id: uuid.UUID, admin: CanAssign, db: DB):
    return trip_desk.close(db, admin, alert_id)
