"""A shop's delivery mode and its own riders.

Delivery mode is who carries the shop's orders once they are packed (see
Store.delivery_mode). Changing it only affects orders marked ready *after* the
change -- deliveries already created, offered or in a rider's hands keep the
scope they were opened with. That falls out of the design rather than needing
code: the mode is read in exactly one place, when an offer is opened.

Riders: a shop invites people by phone; they install the ODOS Rider app and
apply with that number (courier_application_service). Removing a rider suspends
them with "Removed by vendor" rather than moving them into ODOS's own pool --
a shop's decision about its staff must not silently make someone an ODOS rider.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.controllers.vendor._shared import get_vendor_store, require_vendor_access
from app.core.phone import normalize_ghana_phone
from app.models import Courier, Store, User, VendorRiderInvite
from app.models.courier import COURIER_ACTIVE, COURIER_SUSPENDED
from app.models.delivery_zone import INVITE_PENDING, INVITE_REVOKED
from app.schemas.vendor import (
    VendorRider,
    VendorRiderInviteCreate,
    VendorRiderInviteRead,
    VendorRidersRead,
)
from app.services.delivery_admin_actions import suspend_courier
from app.services.delivery_dispatch_service import DELIVERY_MODES, MODE_OWN
from app.services.delivery_zone_service import odos_delivery_available

REMOVED_BY_VENDOR = "Removed by vendor"
MAX_PENDING_INVITES = 30


def active_rider_count(db: Session, store_id: str) -> int:
    return int(
        db.scalar(
            select(func.count(Courier.id)).where(
                Courier.vendor_id == store_id, Courier.status == COURIER_ACTIVE
            )
        )
        or 0
    )


def delivery_mode_fields(db: Session, store: Store) -> dict:
    return {
        "delivery_mode": store.delivery_mode or MODE_OWN,
        "hybrid_fallback_minutes": int(store.hybrid_fallback_minutes or 10),
        "odos_delivery_available": odos_delivery_available(db, store),
        "active_rider_count": active_rider_count(db, store.id),
    }


def apply_delivery_mode(
    db: Session,
    store: Store,
    *,
    delivery_mode: str | None,
    hybrid_fallback_minutes: int | None,
) -> dict | None:
    """Set mode/fallback on a store. Returns {before, after} when anything
    changed (for audit), else None. Raises 422 for a mode ODOS can't serve."""
    before = {
        "delivery_mode": store.delivery_mode,
        "hybrid_fallback_minutes": store.hybrid_fallback_minutes,
    }
    if delivery_mode is not None:
        if delivery_mode not in DELIVERY_MODES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Choose own, odos or hybrid.",
            )
        if (
            delivery_mode != MODE_OWN
            and delivery_mode != store.delivery_mode
            and not odos_delivery_available(db, store)
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "ODOS riders don't cover this shop's area yet, so it can't switch to "
                    "ODOS delivery. Keep delivering with your own riders for now."
                ),
            )
        store.delivery_mode = delivery_mode
        if delivery_mode != MODE_OWN and store.odos_delivery_since is None:
            store.odos_delivery_since = datetime.now(UTC)
    if hybrid_fallback_minutes is not None:
        if not 2 <= hybrid_fallback_minutes <= 120:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The fallback must be between 2 and 120 minutes.",
            )
        store.hybrid_fallback_minutes = hybrid_fallback_minutes
    after = {
        "delivery_mode": store.delivery_mode,
        "hybrid_fallback_minutes": store.hybrid_fallback_minutes,
    }
    return {"before": before, "after": after} if before != after else None


# --------------------------------------------------------------------------
# Riders
# --------------------------------------------------------------------------


def _require_store(db: Session, user: User) -> Store:
    require_vendor_access(user)
    store = get_vendor_store(db, user)
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No managed store was found for this vendor.",
        )
    return store


def _safe_phone(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return normalize_ghana_phone(value)
    except HTTPException:
        return value


def _invite_read(invite: VendorRiderInvite) -> VendorRiderInviteRead:
    return VendorRiderInviteRead(
        id=invite.id,
        full_name=invite.full_name,
        phone_number=invite.phone_number,
        status=invite.status,
        created_at=invite.created_at,
    )


def list_vendor_riders(db: Session, user: User) -> VendorRidersRead:
    store = _require_store(db, user)
    rows = db.execute(
        select(Courier, User)
        .join(User, User.id == Courier.user_id)
        .where(Courier.vendor_id == store.id)
        .order_by(Courier.is_online.desc(), User.full_name.asc())
    ).all()
    # A rider the shop removed stays visible only until it's acknowledged as
    # removed; any other suspension (by ODOS) is shown so the shop knows why
    # the rider isn't getting work.
    riders = [
        VendorRider(
            courier_id=courier.id,
            full_name=rider_user.full_name,
            phone_number=_safe_phone(rider_user.phone_number),
            vehicle_type=getattr(courier.vehicle_type, "value", courier.vehicle_type),
            plate_number=courier.plate_number,
            status=courier.status,
            is_online=bool(courier.is_online),
            total_deliveries=courier.total_deliveries or 0,
            rating=courier.rating,
            last_active_at=courier.location_updated_at or courier.updated_at,
        )
        for courier, rider_user in rows
        if courier.suspended_reason != REMOVED_BY_VENDOR
    ]
    invites = db.scalars(
        select(VendorRiderInvite)
        .where(VendorRiderInvite.vendor_id == store.id, VendorRiderInvite.status == INVITE_PENDING)
        .order_by(VendorRiderInvite.created_at.desc())
    ).all()
    return VendorRidersRead(riders=riders, invites=[_invite_read(i) for i in invites])


def create_vendor_rider_invite(
    db: Session, user: User, payload: VendorRiderInviteCreate
) -> VendorRiderInviteRead:
    store = _require_store(db, user)
    phone = normalize_ghana_phone(payload.phone_number)
    full_name = payload.full_name.strip()

    duplicate = db.scalar(
        select(VendorRiderInvite.id).where(
            VendorRiderInvite.vendor_id == store.id,
            VendorRiderInvite.phone_number == phone,
            VendorRiderInvite.status == INVITE_PENDING,
        )
    )
    if duplicate:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You've already invited this number. Revoke the old invite to send a new one.",
        )
    for rider_phone in db.scalars(
        select(User.phone_number)
        .join(Courier, Courier.user_id == User.id)
        .where(Courier.vendor_id == store.id, Courier.status == COURIER_ACTIVE)
    ).all():
        if _safe_phone(rider_phone) == phone:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This number already belongs to one of your riders.",
            )

    waiting = db.scalar(
        select(func.count(VendorRiderInvite.id)).where(
            VendorRiderInvite.vendor_id == store.id, VendorRiderInvite.status == INVITE_PENDING
        )
    )
    if waiting >= MAX_PENDING_INVITES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"You have {waiting} invites waiting for an answer. Revoke some before sending more.",
        )

    invite = VendorRiderInvite(
        vendor_id=store.id,
        full_name=full_name,
        phone_number=phone,
        status=INVITE_PENDING,
        created_by_user_id=user.id,
    )
    try:
        with db.begin_nested():
            db.add(invite)
            db.flush()
    except IntegrityError:
        # Two taps at once: the partial unique index is the real guard.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You've already invited this number.",
        ) from None
    db.commit()
    db.refresh(invite)
    return _invite_read(invite)


def revoke_vendor_rider_invite(db: Session, user: User, invite_id: uuid.UUID) -> None:
    store = _require_store(db, user)
    invite = db.scalar(
        select(VendorRiderInvite).where(
            VendorRiderInvite.id == invite_id, VendorRiderInvite.vendor_id == store.id
        )
    )
    if invite is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invite not found.")
    if invite.status != INVITE_PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only a pending invite can be revoked.",
        )
    invite.status = INVITE_REVOKED
    db.commit()


def remove_vendor_rider(db: Session, user: User, courier_id: uuid.UUID) -> None:
    store = _require_store(db, user)
    courier = db.scalar(
        select(Courier)
        .where(Courier.id == courier_id, Courier.vendor_id == store.id)
        .with_for_update()
    )
    if courier is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rider not found.")
    if courier.status == COURIER_SUSPENDED and courier.suspended_reason == REMOVED_BY_VENDOR:
        return
    suspend_courier(db, user, courier, REMOVED_BY_VENDOR)
    db.commit()
