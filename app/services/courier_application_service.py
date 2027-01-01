"""Rider applications: submit, auto-approve from a vendor invite, approve, reject.

Mirrors how a vendor becomes a vendor (VendorApplication -> Store): the
application is the history, the Courier row is the operational profile created
only on approval, and `users.courier_status` is the flag the rest of the app
(require_courier_access, User.roles) already reads.

The invite shortcut
-------------------
A shop can invite a rider by phone number. When someone applies with that
number, they are asked whether they want to ride for that shop (answer_invite).
Joining a fleet means carrying only that shop's orders and being paid by it, so
a shop typing in numbers must never decide it for anyone. Once they accept, the
shop has already vouched for them, so the application is approved on the spot --
but only when the number is *verified on the applicant's account*: typing
someone else's number into a form must not be enough to join a shop's fleet. An
unverified match waits for normal review, with the shop on file for the admin.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.phone import normalize_ghana_phone
from app.models import (
    Courier,
    CourierApplication,
    CourierStatus,
    Store,
    User,
    VehicleType,
    VendorRiderInvite,
)
from app.models.courier import COURIER_ACTIVE
from app.models.delivery_zone import INVITE_ACCEPTED, INVITE_DECLINED, INVITE_PENDING
from app.models.user_verified_phone import UserVerifiedPhone
from app.schemas.courier import CourierApplicationCreate, CourierApplicationRead, NamedRef
from app.services.delivery_notifications import notify_user


def _status_value(value) -> str:
    return value.value if hasattr(value, "value") else str(value)


def serialize_application(db: Session, application: CourierApplication) -> CourierApplicationRead:
    store = db.get(Store, application.vendor_id) if application.vendor_id else None
    return CourierApplicationRead(
        id=application.id,
        status=_status_value(application.status),
        full_name=application.full_name,
        phone_number=application.phone_number,
        vehicle_type=_status_value(application.vehicle_type),
        plate_number=application.plate_number,
        region=application.region,
        city=application.city,
        licence_expires_at=application.licence_expires_at,
        rejection_reason=application.rejection_reason,
        submitted_at=application.submitted_at,
        reviewed_at=application.reviewed_at,
        vendor=NamedRef(id=store.id, name=store.title) if store else None,
        invited_by=_unanswered_invite_from(db, application),
        documents=documents_on_file(application),
    )


def _unanswered_invite_from(db: Session, application: CourierApplication) -> NamedRef | None:
    if application.invite_id is None or application.vendor_id is not None:
        return None
    if _status_value(application.status) not in (CourierStatus.PENDING.value, CourierStatus.UNDER_REVIEW.value):
        return None
    invite = db.get(VendorRiderInvite, application.invite_id)
    store = db.get(Store, invite.vendor_id) if invite and invite.status == INVITE_PENDING else None
    return NamedRef(id=store.id, name=store.title) if store else None


def answer_invite(db: Session, user: User, *, accept: bool) -> CourierApplicationRead:
    """The applicant's own word on riding for the shop that invited them."""
    application = db.scalar(
        select(CourierApplication).where(CourierApplication.user_id == user.id).with_for_update()
    )
    if application is None or _unanswered_invite_from(db, application) is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="That invitation is no longer open."
        )
    invite = db.scalar(
        select(VendorRiderInvite).where(VendorRiderInvite.id == application.invite_id).with_for_update()
    )
    if accept:
        application.vendor_id = invite.vendor_id
        if _phone_is_verified_for(db, user, application.phone_number):
            _approve(db, application, reviewer=None, invite=invite)
    else:
        invite.status = INVITE_DECLINED
        db.flush()
        another = _pending_invite_for(db, application.phone_number)
        application.invite_id = another.id if another else None
    db.commit()
    db.refresh(application)
    return serialize_application(db, application)


def documents_on_file(application: CourierApplication) -> list[str]:
    from app.schemas.courier import DOCUMENT_KINDS

    return [kind for kind in DOCUMENT_KINDS if getattr(application, f"{kind}_document_key", None)]


def _own_document_key(user: User, key: str | None) -> str | None:
    """A document key the applicant uploaded themselves. Keys are stored under
    a folder named for the uploader (upload_application_document), so a key
    lifted from someone else's application is refused rather than attached."""
    if key is None:
        return None
    if not key.startswith(("s3:", "cloudinary:")) or f"/{user.id}/" not in key:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Upload the document first and send the key it returned.",
        )
    return key


def _phone_is_verified_for(db: Session, user: User, phone: str) -> bool:
    if user.phone_verified and user.phone_number:
        try:
            if normalize_ghana_phone(user.phone_number) == phone:
                return True
        except HTTPException:
            pass
    return bool(
        db.scalar(
            select(UserVerifiedPhone.id)
            .where(UserVerifiedPhone.user_id == user.id, UserVerifiedPhone.phone == phone)
            .limit(1)
        )
    )


def _pending_invite_for(db: Session, phone: str) -> VendorRiderInvite | None:
    return db.scalar(
        select(VendorRiderInvite)
        .where(VendorRiderInvite.phone_number == phone, VendorRiderInvite.status == INVITE_PENDING)
        .order_by(VendorRiderInvite.created_at.desc())
        .limit(1)
        .with_for_update()
    )


def fetch_my_application(db: Session, user: User) -> CourierApplicationRead:
    application = db.scalar(select(CourierApplication).where(CourierApplication.user_id == user.id))
    if application is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="You haven't applied to ride yet."
        )
    return serialize_application(db, application)


def submit_application(
    db: Session, user: User, payload: CourierApplicationCreate
) -> CourierApplicationRead:
    try:
        vehicle_type = VehicleType(payload.vehicle_type)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Unknown vehicle type. Use one of: {', '.join(v.value for v in VehicleType)}.",
        ) from None
    phone = normalize_ghana_phone(payload.phone_number)
    # Checked before anything is written.
    from app.schemas.courier import DOCUMENT_KINDS

    document_keys = {
        f"{kind}_document_key": _own_document_key(user, getattr(payload, f"{kind}_document_key"))
        for kind in DOCUMENT_KINDS
    }

    lock = (
        select(CourierApplication)
        .where(CourierApplication.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    application = db.scalar(lock)
    if application is None:
        # Two of the same rider's first submits can both read "none"; whichever
        # INSERT lands is the one application, and the loser's locked SELECT then
        # updates it instead of hitting the unique user_id as a 500. The columns
        # here only satisfy NOT NULL -- everything is overwritten below.
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        db.execute(
            pg_insert(CourierApplication)
            .values(
                id=uuid.uuid4(),
                user_id=user.id,
                full_name=payload.full_name,
                phone_number=phone,
                vehicle_type=vehicle_type,
                region=payload.region,
                city=payload.city,
            )
            .on_conflict_do_nothing(index_elements=["user_id"])
        )
        application = db.scalar(lock)

    if _status_value(application.status) == CourierStatus.APPROVED.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You're already an approved ODOS rider.",
        )
    if user.courier_status == CourierStatus.SUSPENDED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Rider access is suspended for this account. Contact ODOS support.",
        )

    now = datetime.now(UTC)
    application.full_name = payload.full_name
    application.phone_number = phone
    application.vehicle_type = vehicle_type
    application.plate_number = payload.plate_number
    # Re-submitting without an identity detail or document keeps the one already
    # on file, so an older app build that omits a field can't wipe the Ghana Card
    # number, licence or photos a review already has.
    application.ghana_card_number = payload.ghana_card_number or application.ghana_card_number
    application.id_document_url = payload.id_document_url or application.id_document_url
    application.licence_number = payload.licence_number or application.licence_number
    application.licence_document_url = payload.licence_document_url or application.licence_document_url
    application.licence_expires_at = payload.licence_expires_at or application.licence_expires_at
    application.vehicle_photo_url = payload.vehicle_photo_url or application.vehicle_photo_url
    for field, supplied in document_keys.items():
        if supplied is not None:
            setattr(application, field, supplied)
    application.region = payload.region
    application.city = payload.city
    application.status = CourierStatus.PENDING
    application.rejection_reason = None
    application.reviewed_at = None
    application.reviewed_by_user_id = None
    application.submitted_at = now
    application.vendor_id = None
    application.invite_id = None

    user.courier_status = CourierStatus.PENDING
    user.courier_rejection_reason = None
    db.flush()

    invite = _pending_invite_for(db, phone)
    if invite is not None:
        application.invite_id = invite.id

    db.commit()
    db.refresh(application)
    return serialize_application(db, application)


def _approve(
    db: Session,
    application: CourierApplication,
    *,
    reviewer: User | None,
    invite: VendorRiderInvite | None = None,
) -> Courier:
    now = datetime.now(UTC)
    user = db.get(User, application.user_id)
    courier = db.scalar(select(Courier).where(Courier.user_id == application.user_id))
    if courier is None:
        courier = Courier(
            user_id=application.user_id,
            vendor_id=application.vendor_id,
            vehicle_type=application.vehicle_type,
            plate_number=application.plate_number,
            status=COURIER_ACTIVE,
        )
        db.add(courier)
    else:
        courier.vendor_id = application.vendor_id
        courier.vehicle_type = application.vehicle_type
        courier.plate_number = application.plate_number

    application.status = CourierStatus.APPROVED
    application.reviewed_at = now
    application.reviewed_by_user_id = reviewer.id if reviewer else None
    application.rejection_reason = None
    if user is not None:
        user.courier_status = CourierStatus.APPROVED
        user.courier_rejection_reason = None
    db.flush()

    store = db.get(Store, application.vendor_id) if application.vendor_id else None
    if invite is not None:
        invite.status = INVITE_ACCEPTED
        invite.accepted_user_id = application.user_id
        invite.accepted_at = now
        if store is not None and store.vendor_user_id:
            notify_user(
                db,
                db.get(User, store.vendor_user_id),
                kind="vendor_rider_joined",
                title="Your rider joined ODOS",
                body=f"{application.full_name} accepted your invite and can now carry your deliveries.",
                icon="bicycle-outline",
                accent="success",
                action_label="See your riders",
                route_type="vendor_riders",
            )

    notify_user(
        db,
        user,
        kind="courier_application_approved",
        title="You're approved to ride with ODOS",
        body=(
            f"You're riding for {store.title}. Go online to start receiving their deliveries."
            if store
            else "Go online to start receiving deliveries near you."
        ),
        accent="success",
        action_label="Go online",
        route_type="courier_home",
    )
    db.flush()
    return courier


def approve_application(db: Session, admin: User, application_id: uuid.UUID) -> CourierApplication:
    application = db.scalar(
        select(CourierApplication).where(CourierApplication.id == application_id).with_for_update()
    )
    if application is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Application not found.")
    if _status_value(application.status) not in {
        CourierStatus.PENDING.value,
        CourierStatus.UNDER_REVIEW.value,
    }:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only a pending application can be approved.",
        )
    invite = None
    if application.invite_id:
        candidate = db.get(VendorRiderInvite, application.invite_id)
        if application.vendor_id is None:
            pass  # They never said yes to the shop, so they ride for ODOS.
        elif candidate is not None and candidate.status == INVITE_PENDING:
            invite = candidate
        elif candidate is not None and candidate.status != INVITE_PENDING:
            # The shop withdrew the invite while the application waited: the
            # rider joins ODOS's own pool, never a fleet that no longer wants them.
            application.vendor_id = None
    _approve(db, application, reviewer=admin, invite=invite)
    return application


def reject_application(
    db: Session, admin: User, application_id: uuid.UUID, reason: str
) -> CourierApplication:
    application = db.scalar(
        select(CourierApplication).where(CourierApplication.id == application_id).with_for_update()
    )
    if application is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Application not found.")
    if _status_value(application.status) not in {
        CourierStatus.PENDING.value,
        CourierStatus.UNDER_REVIEW.value,
    }:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only a pending application can be rejected.",
        )
    application.status = CourierStatus.REJECTED
    application.rejection_reason = reason
    application.reviewed_at = datetime.now(UTC)
    application.reviewed_by_user_id = admin.id
    user = db.get(User, application.user_id)
    if user is not None:
        user.courier_status = CourierStatus.REJECTED
        user.courier_rejection_reason = reason
    db.flush()
    notify_user(
        db,
        user,
        kind="courier_application_rejected",
        title="Your rider application wasn't approved",
        body=f"Reason: {reason} You can fix this and apply again from the rider app.",
        accent="warning",
        action_label="Update application",
        route_type="courier_application",
    )
    return application
