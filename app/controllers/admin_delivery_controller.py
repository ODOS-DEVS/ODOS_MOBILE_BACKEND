"""The admin delivery desk: live deliveries, riders, applications, vendor
fleets, and zones & rider pay.

Reads here are shaped for the dashboard; the rules that decide what may happen
to a delivery or a rider live in app/services/delivery_admin_actions.py and
courier_application_service.py, so the desk and any future caller enforce the
same thing. Every mutation writes the admin audit log in the same transaction
as the change.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta

from fastapi import HTTPException, status
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from app.controllers.vendor_fleet_controller import REMOVED_BY_VENDOR, apply_delivery_mode
from app.models import (
    ACTIVE_STATUSES,
    TERMINAL_STATUSES,
    Courier,
    CourierApplication,
    CourierStatus,
    Delivery,
    DeliveryEvent,
    DeliveryOffer,
    DeliveryStatus,
    DeliveryZone,
    Order,
    Store,
    User,
)
from app.models.courier import COURIER_ACTIVE, COURIER_SUSPENDED
from app.schemas.admin_delivery import (
    AdminDeliveryPage,
    ApplicationDetail,
    ApplicationListItem,
    ApplicationMatch,
    CodeProof,
    DeliveryDetail,
    DeliveryEventItem,
    DeliveryListItem,
    DeliveryOfferItem,
    DeliveryOverview,
    DeliveryProof,
    DeliverySettlement,
    DropoffCodeProof,
    QuoteRead,
    QuoteRequest,
    Ref,
    RiderCandidate,
    RiderCandidates,
    RiderDetail,
    RiderListItem,
    RiderRef,
    RidersOnline,
    RiderStats,
    VendorFleetItem,
    VendorFleetUpdate,
    ZoneCreate,
    ZoneRead,
    ZoneUpdate,
)
from app.services import delivery_admin_actions as actions
from app.services import delivery_zone_service as zones
from app.services.admin_rbac import has_any_permission
from app.services.courier_application_service import (
    approve_application,
    documents_on_file,
    reject_application,
)
from app.services.courier_wallet_service import pending_payout_count
from app.services.delivery_dispatch_service import OFFER_SLA_MINUTES
from app.services.delivery_notifications import notify_user
from app.services.delivery_settlement_service import (
    failed_trip_pay,
    pay_missing_count,
    settlement_for_delivery,
)
from app.services.event_log_service import record_admin_event
from app.services.trip_service import trip_of

S = DeliveryStatus

# --------------------------------------------------------------------------
# Status groups and lateness
# --------------------------------------------------------------------------

AWAITING = frozenset({S.PENDING_ASSIGNMENT.value, S.OFFERED.value})
PROBLEM = frozenset(
    {
        S.CUSTOMER_UNAVAILABLE.value,
        S.DELIVERY_FAILED.value,
        S.RETURN_REQUIRED.value,
        S.RETURNING_TO_VENDOR.value,
        S.RETURNED.value,
        S.DISPUTED.value,
    }
)
IN_PROGRESS = frozenset(ACTIVE_STATUSES) - PROBLEM
STATUS_GROUPS: dict[str, frozenset[str]] = {
    "awaiting": AWAITING,
    "active": IN_PROGRESS,
    "delivered": frozenset({S.DELIVERED.value}),
    "problem": PROBLEM,
    "cancelled": frozenset({S.CANCELLED.value}),
}
ALL_STATUSES = frozenset(s.value for s in DeliveryStatus)

#: Waiting for a rider longer than an offer's SLA is late.
AWAITING_LATE_MINUTES = OFFER_SLA_MINUTES
#: A rider should collect within this long of taking it...
PICKUP_LATE_MINUTES = 30
#: ...and hand it over within this long of collecting it.
DROPOFF_LATE_MINUTES = 60

_PICKUP_LEG = frozenset(
    {
        S.ACCEPTED.value,
        S.EN_ROUTE_TO_PICKUP.value,
        S.ARRIVED_AT_PICKUP.value,
        S.PICKUP_VERIFICATION.value,
    }
)
_DROPOFF_LEG = frozenset(
    {
        S.PICKED_UP.value,
        S.EN_ROUTE_TO_CUSTOMER.value,
        S.ARRIVED_AT_CUSTOMER.value,
        S.DELIVERY_VERIFICATION.value,
        S.CUSTOMER_UNAVAILABLE.value,
    }
)


def _minutes(later: datetime | None, earlier: datetime | None) -> float | None:
    if later is None or earlier is None:
        return None
    return (later - earlier).total_seconds() / 60


def _was_on_time(delivery: Delivery) -> bool:
    to_pickup = _minutes(delivery.picked_up_at, delivery.accepted_at)
    to_door = _minutes(delivery.delivered_at, delivery.picked_up_at)
    if to_pickup is not None and to_pickup > PICKUP_LATE_MINUTES:
        return False
    return not (to_door is not None and to_door > DROPOFF_LATE_MINUTES)


def is_late(delivery: Delivery, now: datetime) -> bool:
    """Late now (for live work) or was late (for completed work)."""
    current = delivery.status
    if current in AWAITING:
        waited = _minutes(now, delivery.created_at)
        return waited is not None and waited > AWAITING_LATE_MINUTES
    if current in _PICKUP_LEG:
        taken = _minutes(now, delivery.accepted_at)
        return taken is not None and taken > PICKUP_LATE_MINUTES
    if current in _DROPOFF_LEG:
        carried = _minutes(now, delivery.picked_up_at)
        return carried is not None and carried > DROPOFF_LATE_MINUTES
    if current == S.DELIVERED.value:
        return not _was_on_time(delivery)
    return False


def _day_start(now: datetime) -> datetime:
    return datetime.combine(now.date(), time.min, tzinfo=UTC)


def _audit(
    db: Session,
    admin: User,
    action: str,
    entity_type: str,
    entity_id,
    *,
    before: dict | None = None,
    after: dict | None = None,
    **metadata,
) -> None:
    record_admin_event(
        db,
        admin_user=admin,
        event_type="delivery",
        action=action,
        entity_type=entity_type,
        entity_id=str(entity_id) if entity_id is not None else None,
        metadata={k: v for k, v in metadata.items() if v is not None} or None,
        before_state=before,
        after_state=after,
        commit=False,
    )


def _store_ref(store: Store | None) -> Ref | None:
    return Ref(id=store.id, name=store.title) if store else None


def _vehicle(value) -> str:
    return getattr(value, "value", value)


# --------------------------------------------------------------------------
# Overview
# --------------------------------------------------------------------------


def delivery_overview(db: Session) -> DeliveryOverview:
    now = datetime.now(UTC)
    today = _day_start(now)

    def count(*where) -> int:
        return int(db.scalar(select(func.count(Delivery.id)).where(*where)) or 0)

    failed_today = int(
        db.scalar(
            select(func.count(func.distinct(DeliveryEvent.delivery_id))).where(
                DeliveryEvent.event == "fail_delivery", DeliveryEvent.occurred_at >= today
            )
        )
        or 0
    )
    fleet_of = case((Courier.vendor_id.is_(None), "odos"), else_="vendor")
    online = dict(
        db.execute(
            select(fleet_of, func.count(Courier.id))
            .where(Courier.is_online.is_(True), Courier.status == COURIER_ACTIVE)
            .group_by(fleet_of)
        ).all()
    )
    pending_applications = int(
        db.scalar(
            select(func.count(CourierApplication.id)).where(
                CourierApplication.status.in_([CourierStatus.PENDING, CourierStatus.UNDER_REVIEW])
            )
        )
        or 0
    )
    picked_today = db.execute(
        select(Delivery.created_at, Delivery.picked_up_at).where(Delivery.picked_up_at >= today)
    ).all()
    waits = [m for m in (_minutes(p, c) for c, p in picked_today) if m is not None]
    completed_7d = db.scalars(
        select(Delivery).where(
            Delivery.status == S.DELIVERED.value, Delivery.delivered_at >= now - timedelta(days=7)
        )
    ).all()
    live = db.scalars(select(Delivery).where(Delivery.status.not_in(TERMINAL_STATUSES))).all()

    return DeliveryOverview(
        awaiting_rider=count(Delivery.status.in_(AWAITING)),
        in_progress=count(Delivery.status.in_(IN_PROGRESS)),
        delivered_today=count(Delivery.status == S.DELIVERED.value, Delivery.delivered_at >= today),
        failed_today=failed_today,
        riders_online=RidersOnline(
            odos=int(online.get("odos", 0)), vendor=int(online.get("vendor", 0))
        ),
        pending_applications=pending_applications,
        avg_minutes_to_pickup_today=round(sum(waits) / len(waits), 1) if waits else None,
        on_time_rate_7d=(
            round(sum(1 for d in completed_7d if _was_on_time(d)) / len(completed_7d), 4)
            if completed_7d
            else None
        ),
        late_now=sum(1 for d in live if is_late(d, now)),
        pay_missing_count=pay_missing_count(db),
        pending_rider_payouts=pending_payout_count(db),
    )


# --------------------------------------------------------------------------
# Deliveries
# --------------------------------------------------------------------------


def _delivery_item(db: Session, delivery: Delivery, now: datetime) -> DeliveryListItem:
    order = db.get(Order, delivery.order_id)
    store = db.get(Store, delivery.vendor_id) if delivery.vendor_id else None
    courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
    rider_user = db.get(User, courier.user_id) if courier else None
    zone = db.get(DeliveryZone, delivery.zone_id) if delivery.zone_id else None
    return DeliveryListItem(
        id=delivery.id,
        order_id=delivery.order_id,
        order_number=order.order_number if order else None,
        status=delivery.status,
        fleet=delivery.fleet,
        store=_store_ref(store),
        rider=(
            RiderRef(
                courier_id=courier.id,
                full_name=rider_user.full_name if rider_user else None,
                phone_number=rider_user.phone_number if rider_user else None,
            )
            if courier
            else None
        ),
        zone=Ref(id=str(zone.id), name=zone.name) if zone else None,
        dropoff_area=delivery.dropoff_area,
        distance_km=delivery.distance_km,
        rider_pay_amount=delivery.rider_pay_amount,
        trip_id=delivery.trip_id,
        trip_kind=trip.kind if (trip := trip_of(db, delivery)) else None,
        created_at=delivery.created_at,
        accepted_at=delivery.accepted_at,
        picked_up_at=delivery.picked_up_at,
        delivered_at=delivery.delivered_at,
        is_late=is_late(delivery, now),
    )


def _status_filter(value: str | None) -> frozenset[str] | None:
    if not value:
        return None
    if value in STATUS_GROUPS:
        return STATUS_GROUPS[value]
    if value in ALL_STATUSES:
        return frozenset({value})
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=(
            "Unknown status. Use a group (awaiting, active, delivered, problem, cancelled) "
            "or a delivery status."
        ),
    )


def _page(db: Session, stmt, *, limit: int, offset: int):
    total = int(db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0)
    rows = list(db.scalars(stmt.offset(offset).limit(limit + 1)).all())
    return rows[:limit], len(rows) > limit, total


def list_deliveries(
    db: Session,
    *,
    limit: int,
    offset: int,
    status_: str | None = None,
    fleet: str | None = None,
    vendor_id: str | None = None,
    courier_id: uuid.UUID | None = None,
    zone_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    q: str | None = None,
) -> AdminDeliveryPage[DeliveryListItem]:
    stmt = (
        select(Delivery)
        .join(Order, Order.id == Delivery.order_id)
        .outerjoin(Store, Store.id == Delivery.vendor_id)
        .outerjoin(Courier, Courier.id == Delivery.courier_id)
        .outerjoin(User, User.id == Courier.user_id)
    )
    statuses = _status_filter(status_)
    if statuses is not None:
        stmt = stmt.where(Delivery.status.in_(statuses))
    if fleet:
        stmt = stmt.where(Delivery.fleet == fleet)
    if vendor_id:
        stmt = stmt.where(Delivery.vendor_id == vendor_id)
    if courier_id:
        stmt = stmt.where(Delivery.courier_id == courier_id)
    if zone_id:
        stmt = stmt.where(Delivery.zone_id == zone_id)
    if date_from:
        stmt = stmt.where(Delivery.created_at >= datetime.combine(date_from, time.min, tzinfo=UTC))
    if date_to:
        stmt = stmt.where(
            Delivery.created_at
            < datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=UTC)
        )
    if q and q.strip():
        term = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(Order.order_number.ilike(term), User.full_name.ilike(term), Store.title.ilike(term))
        )
    stmt = stmt.order_by(Delivery.created_at.desc(), Delivery.id.desc())
    rows, has_more, total = _page(db, stmt, limit=limit, offset=offset)
    now = datetime.now(UTC)
    return AdminDeliveryPage[DeliveryListItem](
        items=[_delivery_item(db, d, now) for d in rows], has_more=has_more, total=total
    )


def _get_delivery(db: Session, delivery_id: uuid.UUID) -> Delivery:
    delivery = db.get(Delivery, delivery_id)
    if delivery is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Delivery not found.")
    return delivery


def delivery_detail(db: Session, admin: User, delivery_id: uuid.UUID) -> DeliveryDetail:
    delivery = _get_delivery(db, delivery_id)
    now = datetime.now(UTC)
    base = _delivery_item(db, delivery, now)
    order = db.get(Order, delivery.order_id)
    # Same boundary the catalogue draws for orders: the street address and the
    # customer's name and phone need delivery.view_proof or
    # orders.view_customer_details. The area is enough to dispatch.
    can_see_customer = has_any_permission(
        db, admin, ["delivery.view_proof", "orders.view_customer_details"]
    )

    events = db.scalars(
        select(DeliveryEvent)
        .where(DeliveryEvent.delivery_id == delivery.id)
        .order_by(DeliveryEvent.occurred_at.asc(), DeliveryEvent.id.asc())
    ).all()
    actor_ids = {e.actor_user_id for e in events if e.actor_user_id}
    names = (
        dict(db.execute(select(User.id, User.full_name).where(User.id.in_(actor_ids))).all())
        if actor_ids
        else {}
    )
    offers = db.scalars(
        select(DeliveryOffer)
        .where(DeliveryOffer.delivery_id == delivery.id)
        .order_by(DeliveryOffer.created_at.asc())
    ).all()

    return DeliveryDetail(
        **base.model_dump(),
        pickup_name=delivery.pickup_name,
        pickup_address=delivery.pickup_address,
        pickup_latitude=delivery.pickup_latitude,
        pickup_longitude=delivery.pickup_longitude,
        dropoff_address=delivery.dropoff_address if can_see_customer else None,
        dropoff_latitude=delivery.dropoff_latitude if can_see_customer else None,
        dropoff_longitude=delivery.dropoff_longitude if can_see_customer else None,
        customer_name=(order.address_full_name if order and can_see_customer else None),
        customer_phone=(order.address_phone if order and can_see_customer else None),
        customer_details_visible=can_see_customer,
        rider_pay_breakdown=delivery.rider_pay_breakdown,
        failure_reason=delivery.failure_reason,
        failure_note=delivery.failure_note,
        attempt_count=delivery.attempt_count or 0,
        events=[
            DeliveryEventItem(
                id=e.id,
                kind=e.event,
                from_status=e.from_status,
                to_status=e.to_status,
                actor_role=e.actor_type,
                actor_name=names.get(e.actor_user_id) if e.actor_user_id else None,
                note=((e.context or {}).get("note") or (e.context or {}).get("reason")),
                created_at=e.occurred_at,
            )
            for e in events
        ],
        offers=[
            DeliveryOfferItem(
                id=o.id,
                asked=None if o.invited_courier_ids is None else len(o.invited_courier_ids),
                requested_by=o.requested_by,
                status=o.status,
                vendor_id=o.vendor_id,
                created_at=o.created_at,
                sla_deadline=o.sla_deadline,
                claimed_at=o.claimed_at,
                claimed_by_courier_id=o.claimed_by_courier_id,
                closed_reason=o.closed_reason,
            )
            for o in offers
        ],
        allowed_actions=actions.allowed_actions(delivery),
        proof=_proof(db, delivery),
        settlement=_settlement(db, delivery),
    )


def _proof(db: Session, delivery: Delivery) -> DeliveryProof:
    """Counts, stamps and lock state only -- the codes themselves are never
    shown to staff either; a stuck handover is fixed by resetting."""
    from app.services import delivery_codes as codes

    attempt = codes.current_attempt(db, delivery)
    return DeliveryProof(
        pickup_verified_at=delivery.pickup_verified_at,
        dropoff_verified_at=delivery.dropoff_verified_at,
        dropoff_photo_available=bool(delivery.dropoff_photo_key),
        dropoff_photo_at=delivery.dropoff_photo_at,
        pickup_code=CodeProof(
            attempts_left=codes.attempts_left(delivery.pickup_code_failed_attempts),
            failed_attempts=int(delivery.pickup_code_failed_attempts or 0),
            locked=delivery.pickup_code_locked_at is not None,
            locked_at=delivery.pickup_code_locked_at,
        ),
        dropoff_code=(
            DropoffCodeProof(
                attempts_left=codes.attempts_left(attempt.code_failed_attempts),
                failed_attempts=int(attempt.code_failed_attempts or 0),
                locked=attempt.code_locked_at is not None,
                locked_at=attempt.code_locked_at,
                attempt_number=attempt.attempt_number,
            )
            if attempt is not None
            else None
        ),
    )


def _settlement(db: Session, delivery: Delivery) -> DeliverySettlement:
    courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
    paid_by = "vendor" if (delivery.fleet == "vendor" or (courier and courier.vendor_id)) else "odos"
    credit = settlement_for_delivery(db, delivery)
    return DeliverySettlement(
        paid_by=paid_by,
        rider_credited=credit is not None,
        credited_amount=credit.amount if credit else None,
        credited_at=credit.created_at if credit else None,
        pay_missing=(
            paid_by == "odos"
            and delivery.status == S.DELIVERED.value
            and delivery.rider_pay_amount is None
        ),
        failed_trip_review=delivery.failed_trip_review,
        failed_trip_amount=failed_trip_pay(db, delivery) if delivery.failed_trip_review else None,
        arrival_distance_m=delivery.arrival_distance_m,
    )


def reset_code(db: Session, admin: User, delivery_id: uuid.UUID, which: str) -> DeliveryDetail:
    from app.services.delivery_handover_service import reset_code as _reset

    delivery = _reset(db, admin, delivery_id, which)
    _audit(db, admin, "delivery.reset_code", "delivery", delivery.id, which=which)
    db.commit()
    return delivery_detail(db, admin, delivery.id)


async def dropoff_photo(db: Session, admin: User, delivery_id: uuid.UUID) -> tuple[bytes, str]:
    from app.services.media_service import fetch_private_document

    delivery = _get_delivery(db, delivery_id)
    if not delivery.dropoff_photo_key:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No drop-off photo on file.")
    return await fetch_private_document(delivery.dropoff_photo_key)


def _snapshot(delivery: Delivery) -> dict:
    return {
        "status": delivery.status,
        "courier_id": str(delivery.courier_id) if delivery.courier_id else None,
    }


def assign(
    db: Session, admin: User, delivery_id: uuid.UUID, courier_id: uuid.UUID, note: str | None
) -> DeliveryDetail:
    before = _snapshot(_get_delivery(db, delivery_id))
    delivery = actions.assign_delivery(db, admin, delivery_id, courier_id, note)
    _audit(
        db, admin, "delivery.assign", "delivery", delivery.id,
        before=before, after=_snapshot(delivery), note=note,
    )
    db.commit()
    return delivery_detail(db, admin, delivery.id)


def unassign(db: Session, admin: User, delivery_id: uuid.UUID, reason: str) -> DeliveryDetail:
    before = _snapshot(_get_delivery(db, delivery_id))
    delivery = actions.unassign_delivery(db, admin, delivery_id, reason)
    _audit(
        db, admin, "delivery.unassign", "delivery", delivery.id,
        before=before, after=_snapshot(delivery), reason=reason,
    )
    db.commit()
    return delivery_detail(db, admin, delivery.id)


def cancel(db: Session, admin: User, delivery_id: uuid.UUID, reason: str) -> DeliveryDetail:
    before = _snapshot(_get_delivery(db, delivery_id))
    delivery = actions.cancel_delivery(db, admin, delivery_id, reason)
    _audit(
        db, admin, "delivery.cancel", "delivery", delivery.id,
        before=before, after=_snapshot(delivery), reason=reason,
    )
    db.commit()
    return delivery_detail(db, admin, delivery.id)


def rider_candidates(db: Session, delivery_id: uuid.UUID) -> RiderCandidates:
    from app.services import rider_matching as matching

    delivery = _get_delivery(db, delivery_id)
    found = matching.candidates(db, delivery)
    if delivery.vendor_id:
        found += matching.candidates(db, delivery, vendor_scope=delivery.vendor_id)
        found.sort(key=lambda c: (c.declined, not c.suited, c.score))
    best = next((c for c in found if c.minutes is not None and c.suited and not c.declined), None)
    return RiderCandidates(
        items=[
            RiderCandidate(
                courier_id=c.courier.id,
                full_name=c.user.full_name,
                phone_number=c.user.phone_number,
                fleet="vendor" if c.courier.vendor_id else "odos",
                vehicle_type=_vehicle(c.courier.vehicle_type),
                distance_km=c.distance_km,
                minutes_away=c.minutes,
                suited=c.suited,
                declined=c.declined,
                rating=c.courier.rating,
                total_deliveries=c.courier.total_deliveries or 0,
                recommended=c is best,
            )
            for c in found
        ]
    )


def report_lost(
    db: Session, admin: User, delivery_id: uuid.UUID, reason: str, *, suspend: bool, pay_shop: bool = True
) -> DeliveryDetail:
    from app.controllers.order_cancellation_controller import refund_wallet_payments_now
    from app.services.delivery_loss_service import report_lost as _report

    before = _snapshot(_get_delivery(db, delivery_id))
    delivery = _report(db, admin, delivery_id, reason, suspend=suspend, pay_shop=pay_shop)
    _audit(
        db, admin, "delivery.report_lost", "delivery", delivery.id,
        before=before, after=_snapshot(delivery), reason=reason, rider_suspended=suspend, shop_repaid=pay_shop,
    )
    db.commit()
    refund_wallet_payments_now(db, delivery.order, admin, actor_role="admin")
    return delivery_detail(db, admin, delivery_id)


def decide_trip_pay(
    db: Session, admin: User, delivery_id: uuid.UUID, *, pay: bool, note: str | None
) -> DeliveryDetail:
    from app.services.delivery_loss_service import decide_failed_trip_pay

    delivery = decide_failed_trip_pay(db, admin, delivery_id, pay=pay)
    _audit(
        db, admin, "delivery.trip_pay", "delivery", delivery.id,
        after={"failed_trip_review": delivery.failed_trip_review}, note=note,
    )
    db.commit()
    return delivery_detail(db, admin, delivery.id)


def confirm_return(db: Session, admin: User, delivery_id: uuid.UUID, note: str | None) -> DeliveryDetail:
    from app.services.delivery_return_service import confirm_return as _confirm

    before = _snapshot(_get_delivery(db, delivery_id))
    delivery = _confirm(db, delivery_id, actor=admin, actor_type="admin", note=note)
    after = _snapshot(delivery)
    if after != before:
        _audit(
            db, admin, "delivery.confirm_return", "delivery", delivery.id,
            before=before, after=after, note=note,
        )
    db.commit()
    return delivery_detail(db, admin, delivery.id)


# --------------------------------------------------------------------------
# Riders
# --------------------------------------------------------------------------


def _active_delivery_ids(db: Session, courier_ids: list[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
    if not courier_ids:
        return {}
    return dict(
        db.execute(
            select(Delivery.courier_id, Delivery.id).where(
                Delivery.courier_id.in_(courier_ids), Delivery.status.in_(ACTIVE_STATUSES)
            )
        ).all()
    )


def _rider_item(
    db: Session, courier: Courier, user: User | None, active_delivery_id: uuid.UUID | None
) -> RiderListItem:
    store = db.get(Store, courier.vendor_id) if courier.vendor_id else None
    return RiderListItem(
        courier_id=courier.id,
        user_id=courier.user_id,
        full_name=user.full_name if user else None,
        phone_number=user.phone_number if user else None,
        fleet="vendor" if courier.vendor_id else "odos",
        vendor=_store_ref(store),
        vehicle_type=_vehicle(courier.vehicle_type),
        plate_number=courier.plate_number,
        status=courier.status,
        is_online=bool(courier.is_online),
        location_updated_at=courier.location_updated_at,
        current_latitude=courier.current_latitude,
        current_longitude=courier.current_longitude,
        total_deliveries=courier.total_deliveries or 0,
        rating=courier.rating,
        active_delivery_id=active_delivery_id,
        joined_at=courier.created_at,
    )


def list_riders(
    db: Session,
    *,
    limit: int,
    offset: int,
    fleet: str | None = None,
    status_: str | None = None,
    online: bool | None = None,
    vendor_id: str | None = None,
    q: str | None = None,
) -> AdminDeliveryPage[RiderListItem]:
    stmt = select(Courier).join(User, User.id == Courier.user_id)
    if fleet == "odos":
        stmt = stmt.where(Courier.vendor_id.is_(None))
    elif fleet == "vendor":
        stmt = stmt.where(Courier.vendor_id.is_not(None))
    if status_:
        stmt = stmt.where(Courier.status == status_)
    if online is not None:
        stmt = stmt.where(Courier.is_online.is_(online))
    if vendor_id:
        stmt = stmt.where(Courier.vendor_id == vendor_id)
    if q and q.strip():
        term = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                User.full_name.ilike(term),
                User.phone_number.ilike(term),
                Courier.plate_number.ilike(term),
            )
        )
    # Online first, then the most recently active -- the order a dispatcher
    # picks riders in.
    stmt = stmt.order_by(
        Courier.is_online.desc(),
        Courier.location_updated_at.desc().nulls_last(),
        Courier.created_at.desc(),
        Courier.id.asc(),
    )
    rows, has_more, total = _page(db, stmt, limit=limit, offset=offset)
    active = _active_delivery_ids(db, [c.id for c in rows])
    return AdminDeliveryPage[RiderListItem](
        items=[_rider_item(db, c, db.get(User, c.user_id), active.get(c.id)) for c in rows],
        has_more=has_more,
        total=total,
    )


def rider_detail(db: Session, courier_id: uuid.UUID) -> RiderDetail:
    courier = db.get(Courier, courier_id)
    if courier is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rider not found.")
    user = db.get(User, courier.user_id)
    now = datetime.now(UTC)
    since = now - timedelta(days=30)
    base = _rider_item(db, courier, user, _active_delivery_ids(db, [courier.id]).get(courier.id))

    delivered = db.scalars(
        select(Delivery).where(
            Delivery.courier_id == courier.id,
            Delivery.status == S.DELIVERED.value,
            Delivery.delivered_at >= since,
        )
    ).all()
    failed = int(
        db.scalar(
            select(func.count(func.distinct(DeliveryEvent.delivery_id))).where(
                DeliveryEvent.event == "fail_delivery",
                DeliveryEvent.actor_user_id == courier.user_id,
                DeliveryEvent.occurred_at >= since,
            )
        )
        or 0
    )
    cancelled = int(
        db.scalar(
            select(func.count(Delivery.id)).where(
                Delivery.courier_id == courier.id,
                Delivery.status == S.CANCELLED.value,
                Delivery.cancelled_at >= since,
            )
        )
        or 0
    )
    to_pickup = [
        m for m in (_minutes(d.picked_up_at, d.accepted_at) for d in delivered) if m is not None
    ]
    earnings = sum(
        (zones.money(d.rider_pay_amount) for d in delivered if d.rider_pay_amount is not None),
        start=zones.money(0),
    )
    application = db.scalar(
        select(CourierApplication).where(CourierApplication.user_id == courier.user_id)
    )
    recent = db.scalars(
        select(Delivery)
        .where(Delivery.courier_id == courier.id)
        .order_by(Delivery.created_at.desc())
        .limit(10)
    ).all()

    return RiderDetail(
        **base.model_dump(),
        stats_30d=RiderStats(
            delivered=len(delivered),
            failed=failed,
            cancelled=cancelled,
            on_time_rate=(
                round(sum(1 for d in delivered if _was_on_time(d)) / len(delivered), 4)
                if delivered
                else None
            ),
            avg_minutes_to_pickup=round(sum(to_pickup) / len(to_pickup), 1) if to_pickup else None,
            earnings=float(earnings),
        ),
        suspended_reason=courier.suspended_reason,
        suspended_at=courier.suspended_at,
        licence_expires_at=application.licence_expires_at if application else None,
        application_id=application.id if application else None,
        recent_deliveries=[_delivery_item(db, d, now) for d in recent],
    )


def suspend_rider(db: Session, admin: User, courier_id: uuid.UUID, reason: str) -> RiderDetail:
    courier = db.scalar(select(Courier).where(Courier.id == courier_id).with_for_update())
    if courier is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rider not found.")
    before = {"status": courier.status, "is_online": courier.is_online}
    actions.suspend_courier(db, admin, courier, reason)
    _audit(
        db, admin, "delivery.rider_suspend", "courier", courier.id,
        before=before, after={"status": courier.status, "is_online": False}, reason=reason,
    )
    notify_user(
        db,
        db.get(User, courier.user_id),
        kind="courier_suspended",
        title="Your rider account is suspended",
        body=f"You can't take new deliveries for now. Reason: {reason}",
        accent="warning",
        route_type="courier_home",
    )
    db.commit()
    return rider_detail(db, courier.id)


def reinstate_rider(db: Session, admin: User, courier_id: uuid.UUID) -> RiderDetail:
    courier = db.scalar(select(Courier).where(Courier.id == courier_id).with_for_update())
    if courier is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Rider not found.")
    if courier.status != COURIER_SUSPENDED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="This rider isn't suspended."
        )
    before = {"status": courier.status, "suspended_reason": courier.suspended_reason}
    if courier.suspended_reason == REMOVED_BY_VENDOR:
        # The shop let them go, so there is no fleet to go back to: they ride for ODOS.
        courier.vendor_id = None
    actions.reinstate_courier(db, courier)
    _audit(
        db, admin, "delivery.rider_reinstate", "courier", courier.id,
        before=before, after={"status": courier.status},
    )
    notify_user(
        db,
        db.get(User, courier.user_id),
        kind="courier_reinstated",
        title="You're back on ODOS",
        body="Your rider account is active again. Go online to receive deliveries.",
        accent="success",
        route_type="courier_home",
    )
    db.commit()
    return rider_detail(db, courier.id)


# --------------------------------------------------------------------------
# Applications
# --------------------------------------------------------------------------


def _application_item(db: Session, app_: CourierApplication) -> ApplicationListItem:
    store = db.get(Store, app_.vendor_id) if app_.vendor_id else None
    return ApplicationListItem(
        id=app_.id,
        user_id=app_.user_id,
        full_name=app_.full_name,
        phone_number=app_.phone_number,
        vehicle_type=_vehicle(app_.vehicle_type),
        region=app_.region,
        city=app_.city,
        status=_vehicle(app_.status),
        submitted_at=app_.submitted_at,
        vendor=_store_ref(store),
    )


def list_applications(
    db: Session, *, limit: int, offset: int, status_: str | None = "pending", q: str | None = None
) -> AdminDeliveryPage[ApplicationListItem]:
    stmt = select(CourierApplication)
    if status_:
        if status_ not in {"pending", "approved", "rejected"}:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Use pending, approved or rejected.",
            )
        if status_ == "pending":
            stmt = stmt.where(
                CourierApplication.status.in_([CourierStatus.PENDING, CourierStatus.UNDER_REVIEW])
            )
        else:
            stmt = stmt.where(CourierApplication.status == CourierStatus(status_))
    if q and q.strip():
        term = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                CourierApplication.full_name.ilike(term),
                CourierApplication.phone_number.ilike(term),
                CourierApplication.city.ilike(term),
            )
        )
    # Oldest first: a queue is worked from the front.
    stmt = stmt.order_by(CourierApplication.submitted_at.asc(), CourierApplication.id.asc())
    rows, has_more, total = _page(db, stmt, limit=limit, offset=offset)
    return AdminDeliveryPage[ApplicationListItem](
        items=[_application_item(db, a) for a in rows], has_more=has_more, total=total
    )


def application_detail(db: Session, admin: User, application_id: uuid.UUID) -> ApplicationDetail:
    app_ = db.get(CourierApplication, application_id)
    if app_ is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Application not found.")
    documents = has_any_permission(db, admin, ["delivery.manage_personnel"])
    reviewer = db.get(User, app_.reviewed_by_user_id) if app_.reviewed_by_user_id else None
    courier_id = db.scalar(select(Courier.id).where(Courier.user_id == app_.user_id))
    return ApplicationDetail(
        **_application_item(db, app_).model_dump(),
        plate_number=app_.plate_number,
        ghana_card_number=app_.ghana_card_number if documents else None,
        licence_number=app_.licence_number,
        licence_expires_at=app_.licence_expires_at,
        id_document_url=app_.id_document_url if documents else None,
        licence_document_url=app_.licence_document_url if documents else None,
        vehicle_photo_url=app_.vehicle_photo_url if documents else None,
        documents_visible=documents,
        invite_id=app_.invite_id,
        rejection_reason=app_.rejection_reason,
        reviewed_at=app_.reviewed_at,
        reviewed_by_name=reviewer.full_name if reviewer else None,
        courier_id=courier_id,
        documents=documents_on_file(app_) if documents else [],
        matches=_same_details(db, app_) if documents else [],
    )


def _same_details(db: Session, app_: CourierApplication) -> list[ApplicationMatch]:
    """Other applications sharing a detail only one person should have."""

    def plain(value: str | None) -> str:
        return "".join(ch for ch in (value or "").upper() if ch.isalnum())

    details = {
        "phone": CourierApplication.phone_number,
        "ghana_card": CourierApplication.ghana_card_number,
        "licence": CourierApplication.licence_number,
        "plate": CourierApplication.plate_number,
    }
    mine = {name: plain(getattr(app_, column.key)) for name, column in details.items()}
    known = {name: column for name, column in details.items() if len(mine[name]) >= 4}
    if not known:
        return []
    others = db.scalars(
        select(CourierApplication).where(
            CourierApplication.id != app_.id,
            or_(
                *(
                    func.regexp_replace(func.upper(column), "[^A-Z0-9]", "", "g") == mine[name]
                    for name, column in known.items()
                )
            ),
        ).limit(10)
    ).all()
    return [
        ApplicationMatch(
            application_id=other.id,
            full_name=other.full_name,
            status=_matched_status(db, other),
            same=[name for name, column in known.items() if plain(getattr(other, column.key)) == mine[name]],
        )
        for other in others
    ]


def _matched_status(db: Session, app_: CourierApplication) -> str:
    courier = db.scalar(select(Courier).where(Courier.user_id == app_.user_id))
    return courier.status if courier is not None and courier.status == COURIER_SUSPENDED else _vehicle(app_.status)


async def application_document(
    db: Session, admin: User, application_id: uuid.UUID, kind: str
) -> tuple[bytes, str]:
    from app.schemas.courier import DOCUMENT_KINDS
    from app.services.media_service import fetch_private_document

    if kind not in DOCUMENT_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Unknown document kind. Use one of: {', '.join(DOCUMENT_KINDS)}.",
        )
    app_ = db.get(CourierApplication, application_id)
    if app_ is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Application not found.")
    key = getattr(app_, f"{kind}_document_key", None)
    if not key:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That document isn't on file.")
    _audit(db, admin, "delivery.application_document_read", "courier_application", app_.id, kind=kind)
    db.commit()
    return await fetch_private_document(key)


def approve(db: Session, admin: User, application_id: uuid.UUID) -> ApplicationDetail:
    app_ = approve_application(db, admin, application_id)
    _audit(
        db, admin, "delivery.application_approve", "courier_application", app_.id,
        after={"status": "approved", "vendor_id": app_.vendor_id},
    )
    db.commit()
    return application_detail(db, admin, app_.id)


def reject(db: Session, admin: User, application_id: uuid.UUID, reason: str) -> ApplicationDetail:
    app_ = reject_application(db, admin, application_id, reason)
    _audit(
        db, admin, "delivery.application_reject", "courier_application", app_.id,
        after={"status": "rejected"}, reason=reason,
    )
    db.commit()
    return application_detail(db, admin, app_.id)


# --------------------------------------------------------------------------
# Vendor fleets
# --------------------------------------------------------------------------


def _fleet_columns(since: datetime):
    rider_count = (
        select(func.count(Courier.id))
        .where(Courier.vendor_id == Store.id, Courier.status == COURIER_ACTIVE)
        .correlate(Store)
        .scalar_subquery()
    )
    riders_online = (
        select(func.count(Courier.id))
        .where(
            Courier.vendor_id == Store.id,
            Courier.status == COURIER_ACTIVE,
            Courier.is_online.is_(True),
        )
        .correlate(Store)
        .scalar_subquery()
    )
    deliveries = (
        select(func.count(Delivery.id))
        .where(Delivery.vendor_id == Store.id, Delivery.created_at >= since)
        .correlate(Store)
        .scalar_subquery()
    )
    return rider_count, riders_online, deliveries


def _fleet_item(store: Store, rider_count, riders_online, deliveries) -> VendorFleetItem:
    return VendorFleetItem(
        store_id=store.id,
        store_name=store.title,
        delivery_mode=store.delivery_mode,
        hybrid_fallback_minutes=store.hybrid_fallback_minutes,
        odos_delivery_since=store.odos_delivery_since,
        rider_count=int(rider_count or 0),
        riders_online=int(riders_online or 0),
        deliveries_30d=int(deliveries or 0),
        city=store.city,
    )


def list_vendor_fleets(
    db: Session, *, limit: int, offset: int, mode: str | None = None, q: str | None = None
) -> AdminDeliveryPage[VendorFleetItem]:
    since = datetime.now(UTC) - timedelta(days=30)
    where = [Store.deleted_at.is_(None)]
    if mode:
        where.append(Store.delivery_mode == mode)
    if q and q.strip():
        term = f"%{q.strip()}%"
        where.append(or_(Store.title.ilike(term), Store.city.ilike(term)))
    total = int(db.scalar(select(func.count(Store.id)).where(and_(*where))) or 0)
    rows = db.execute(
        select(Store, *_fleet_columns(since))
        .where(and_(*where))
        # Shops using ODOS riders first: that's who this page is about.
        .order_by((Store.delivery_mode == "own").asc(), Store.title.asc(), Store.id.asc())
        .offset(offset)
        .limit(limit + 1)
    ).all()
    return AdminDeliveryPage[VendorFleetItem](
        items=[_fleet_item(*row) for row in rows[:limit]],
        has_more=len(rows) > limit,
        total=total,
    )


def update_vendor_fleet(
    db: Session, admin: User, store_id: str, payload: VendorFleetUpdate
) -> VendorFleetItem:
    store = db.scalar(
        select(Store).where(Store.id == store_id, Store.deleted_at.is_(None)).with_for_update()
    )
    if store is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Store not found.")
    change = apply_delivery_mode(
        db,
        store,
        delivery_mode=payload.delivery_mode,
        hybrid_fallback_minutes=payload.hybrid_fallback_minutes,
    )
    if change:
        _audit(
            db, admin, "delivery.vendor_mode_update", "store", store.id,
            before=change["before"], after=change["after"],
        )
    db.commit()
    since = datetime.now(UTC) - timedelta(days=30)
    row = db.execute(select(Store, *_fleet_columns(since)).where(Store.id == store.id)).one()
    return _fleet_item(*row)


# --------------------------------------------------------------------------
# Zones
# --------------------------------------------------------------------------


def _riders_by_city(db: Session) -> dict[str, int]:
    return {
        city: int(count)
        for city, count in db.execute(
            select(func.lower(CourierApplication.city), func.count(Courier.id))
            .join(Courier, Courier.user_id == CourierApplication.user_id)
            .where(Courier.status == COURIER_ACTIVE)
            .group_by(func.lower(CourierApplication.city))
        ).all()
        if city
    }


_ZONE_TRIP_FIELDS = (
    "extra_shop_pay", "day_runs_enabled", "day_start_pay", "day_per_order", "day_min_pay", "day_min_orders",
    "fast_paused", "pause_reason",
)


def _zone_read(zone: DeliveryZone, riders_by_city: dict[str, int]) -> ZoneRead:
    return ZoneRead(
        id=zone.id,
        name=zone.name,
        region=zone.region,
        city=zone.city,
        center_latitude=zone.center_latitude,
        center_longitude=zone.center_longitude,
        radius_km=float(zone.radius_km),
        is_active=zone.is_active,
        is_default=zone.is_default,
        rider_base_pay=zone.rider_base_pay,
        rider_per_km=zone.rider_per_km,
        rider_min_pay=zone.rider_min_pay,
        busy_bonus=zone.busy_bonus,
        busy_active=zone.busy_active,
        **{field: getattr(zone, field) for field in _ZONE_TRIP_FIELDS},
        active_rider_count=riders_by_city.get(zone.city.lower(), 0) if zone.city else 0,
        created_at=zone.created_at,
        updated_at=zone.updated_at,
    )


_ZONE_FIELDS = (
    "name", "region", "city", "center_latitude", "center_longitude", "radius_km",
    "is_active", "is_default", "rider_base_pay", "rider_per_km", "rider_min_pay",
    "busy_bonus", "busy_active", *_ZONE_TRIP_FIELDS,
)
_ZONE_REQUIRED = frozenset(_ZONE_FIELDS) - {"region", "city", "pause_reason"}


def _zone_state(zone: DeliveryZone) -> dict:
    state = {}
    for field in _ZONE_FIELDS:
        value = getattr(zone, field)
        if value is not None and not isinstance(value, bool | str):
            value = float(value)
        state[field] = value
    return state


def list_zones(db: Session) -> list[ZoneRead]:
    riders = _riders_by_city(db)
    return [
        _zone_read(z, riders)
        for z in db.scalars(
            select(DeliveryZone).order_by(DeliveryZone.is_active.desc(), DeliveryZone.name.asc())
        ).all()
    ]


def _clear_other_defaults(db: Session, zone: DeliveryZone) -> None:
    """At most one active default: making this one the default demotes the
    other before this one lands, so the partial unique index never sees two."""
    if zone.is_active and zone.is_default:
        for other in db.scalars(
            select(DeliveryZone).where(
                DeliveryZone.is_default.is_(True),
                DeliveryZone.is_active.is_(True),
                DeliveryZone.id != zone.id,
            )
        ).all():
            other.is_default = False
        db.flush()


def create_zone(db: Session, admin: User, payload: ZoneCreate) -> ZoneRead:
    zone = DeliveryZone(id=uuid.uuid4(), created_by_user_id=admin.id, **payload.model_dump())
    _clear_other_defaults(db, zone)
    db.add(zone)
    db.flush()
    _audit(db, admin, "delivery.zone_create", "delivery_zone", zone.id, after=_zone_state(zone))
    db.commit()
    db.refresh(zone)
    return _zone_read(zone, _riders_by_city(db))


def _lock_zone(db: Session, zone_id: uuid.UUID) -> DeliveryZone:
    zone = db.scalar(select(DeliveryZone).where(DeliveryZone.id == zone_id).with_for_update())
    if zone is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Zone not found.")
    return zone


def update_zone(db: Session, admin: User, zone_id: uuid.UUID, payload: ZoneUpdate) -> ZoneRead:
    """Edits apply to deliveries created from now on. Existing deliveries keep
    the pay frozen on them."""
    zone = _lock_zone(db, zone_id)
    before = _zone_state(zone)
    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        if value is None and field in _ZONE_REQUIRED:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"{field.replace('_', ' ').capitalize()} can't be empty.",
            )
    for field, value in changes.items():
        setattr(zone, field, value)
    _clear_other_defaults(db, zone)
    db.flush()
    _audit(
        db, admin, "delivery.zone_update", "delivery_zone", zone.id,
        before=before, after=_zone_state(zone),
    )
    db.commit()
    db.refresh(zone)
    return _zone_read(zone, _riders_by_city(db))


def deactivate_zone(db: Session, admin: User, zone_id: uuid.UUID) -> ZoneRead:
    """Never deletes: deliveries point at zones and keep their frozen pay."""
    zone = _lock_zone(db, zone_id)
    before = _zone_state(zone)
    zone.is_active = False
    db.flush()
    _audit(
        db, admin, "delivery.zone_deactivate", "delivery_zone", zone.id,
        before=before, after=_zone_state(zone),
    )
    db.commit()
    db.refresh(zone)
    return _zone_read(zone, _riders_by_city(db))


def zone_quote(db: Session, payload: QuoteRequest) -> QuoteRead:
    result = zones.quote(
        db,
        pickup_latitude=payload.pickup_latitude,
        pickup_longitude=payload.pickup_longitude,
        dropoff_latitude=payload.dropoff_latitude,
        dropoff_longitude=payload.dropoff_longitude,
    )
    return QuoteRead(
        zone=Ref(id=str(result.zone.id), name=result.zone.name) if result.zone else None,
        distance_km=float(result.distance_km) if result.distance_km is not None else None,
        rider_pay_amount=float(result.amount) if result.amount is not None else None,
        rider_pay_breakdown=result.breakdown,
    )
