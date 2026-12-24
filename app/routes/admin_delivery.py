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
from sqlalchemy.orm import Session

from app.controllers import admin_delivery_controller as desk
from app.core.admin_permissions import require_permission
from app.core.database import get_db
from app.models import User
from app.routes.admin_list_params import AdminListParams
from app.schemas.admin_delivery import (
    AdminDeliveryPage,
    ApplicationDetail,
    ApplicationListItem,
    AssignRequest,
    DeliveryDetail,
    DeliveryListItem,
    DeliveryOverview,
    QuoteRead,
    QuoteRequest,
    ReasonRequest,
    RiderDetail,
    RiderListItem,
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
DB = Annotated[Session, Depends(get_db)]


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


@router.post("/deliveries/{delivery_id}/unassign", response_model=DeliveryDetail)
def post_unassign(delivery_id: uuid.UUID, payload: ReasonRequest, admin: CanAssign, db: DB):
    return desk.unassign(db, admin, delivery_id, payload.reason)


@router.post("/deliveries/{delivery_id}/cancel", response_model=DeliveryDetail)
def post_cancel(delivery_id: uuid.UUID, payload: ReasonRequest, admin: CanAssign, db: DB):
    return desk.cancel(db, admin, delivery_id, payload.reason)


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
