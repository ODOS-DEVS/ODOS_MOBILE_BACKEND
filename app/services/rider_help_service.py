"""A rider in trouble.

* Danger: ODOS sees at once who it is, where they are and what they carry. The
  phone calls 112 itself; nothing here replaces that.
* Breakdown: ODOS picks another rider, who rides to the first one. The first
  reads out a four digit code, the second types it, and everything on board is
  theirs from then on. Both are paid for what they did.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ACTIVE_STATUSES, Courier, Delivery, DeliveryEvent, RiderAlert, User
from app.models.courier import COURIER_ACTIVE
from app.services import delivery_codes as codes
from app.services import trip_service as trips
from app.services.delivery_notifications import notify_user
from app.services.delivery_zone_service import compute_rider_pay, haversine_km, resolve_zone, road_distance_km

DANGER, BREAKDOWN = "danger", "breakdown"


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _tell_staff(db: Session, title: str, body: str, delivery_id: uuid.UUID | None, kind: str) -> None:
    from app.services.delivery_ops_monitor_service import _admin_users

    for admin in _admin_users(db):
        notify_user(
            db, admin, kind=kind, title=title, body=body, accent="warning", action_label="Open",
            route_type="rider_alert", route_target_id=str(delivery_id or ""),
        )


def raise_alert(
    db: Session, user: User, courier: Courier, kind: str, *, note: str | None,
    latitude: float | None, longitude: float | None,
) -> RiderAlert:
    open_one = db.scalar(
        select(RiderAlert).where(
            RiderAlert.courier_id == courier.id, RiderAlert.kind == kind, RiderAlert.status == "open"
        ).order_by(RiderAlert.created_at.desc()).limit(1)
    )
    step = trips.next_step(db, courier)
    if kind == BREAKDOWN and (step is None or not _on_board(db, courier)):
        raise _conflict("You have nothing on board. Hand the delivery back instead and it goes to another rider.")
    alert = open_one or RiderAlert(courier_id=courier.id, kind=kind)
    alert.delivery_id = step.id if step else None
    alert.note = (note or "").strip()[:300] or alert.note
    alert.latitude = latitude if latitude is not None else courier.current_latitude
    alert.longitude = longitude if longitude is not None else courier.current_longitude
    if open_one is None:
        db.add(alert)
        name = user.full_name or "A rider"
        _tell_staff(
            db,
            f"{name} needs help now" if kind == DANGER else f"{name} broke down",
            f"Call {user.phone_number or 'them'}. "
            + ("They pressed the danger button." if kind == DANGER else "Send another rider to take over their packages."),
            alert.delivery_id, "rider_danger" if kind == DANGER else "rider_breakdown",
        )
    db.commit()
    return alert


def _on_board(db: Session, courier: Courier) -> list[Delivery]:
    """Everything of the rider's current job, once at least part of it is on the bike."""
    step = trips.next_step(db, courier)
    if step is None:
        return []
    job = [d for d in trips.job_of(db, step) if d.courier_id == courier.id and d.status in ACTIVE_STATUSES]
    return job if any(d.picked_up_at for d in job) else []


def send_rescue(db: Session, admin: User, alert_id: uuid.UUID, courier_id: uuid.UUID) -> RiderAlert:
    alert = db.scalar(select(RiderAlert).where(RiderAlert.id == alert_id).with_for_update())
    if alert is None or alert.kind != BREAKDOWN or alert.status != "open":
        raise _conflict("This breakdown has already been dealt with.")
    other = db.get(Courier, courier_id)
    if other is None or other.status != COURIER_ACTIVE or other.vendor_id is not None or other.id == alert.courier_id:
        raise _conflict("Choose another active ODOS rider.")
    if trips.jobs_held(db, other.id):
        raise _conflict("That rider is already carrying a delivery.")
    if other.id != alert.rescue_courier_id:
        if trips.helping_or_stuck(db, other.id):
            raise _conflict("That rider is already helping someone else.")
        _stand_down(db, alert)
    alert.rescue_courier_id = other.id
    alert.code_cipher, alert.code_failed_attempts = codes.seal(codes.new_code()), 0
    first = db.get(Courier, alert.courier_id)
    notify_user(
        db, other.user, kind="rider_rescue", title="Take over from another rider",
        body=f"{_name(first)} broke down. Ride to them and type the code they read to you.",
        accent="warning", action_label="Open", route_type="courier_home", route_target_id=str(alert.id),
    )
    notify_user(
        db, first.user, kind="rider_rescue", title="Help is on the way",
        body=f"{_name(other)} is coming for your packages. Read them the code in your app.",
        accent="success", action_label="Open", route_type="courier_home", route_target_id=str(alert.id),
    )
    db.commit()
    return alert


def _name(courier: Courier | None) -> str:
    return ((courier.user.full_name if courier and courier.user else "") or "").strip().split(" ")[0] or "A rider"


def _stand_down(db: Session, alert: RiderAlert) -> None:
    """Whoever was on the way can turn back."""
    helper = db.get(Courier, alert.rescue_courier_id) if alert.rescue_courier_id else None
    if helper is not None:
        notify_user(
            db, helper.user, kind="rider_rescue", title="You can turn back",
            body=f"{_name(db.get(Courier, alert.courier_id))} doesn't need you any more. Thank you for going.",
            accent="neutral", action_label="Open", route_type="courier_home", route_target_id=str(alert.id),
        )


def ride_on(db: Session, courier: Courier, alert_id: uuid.UUID) -> None:
    """The bike works again before anybody took over."""
    alert = db.scalar(
        select(RiderAlert).where(
            RiderAlert.id == alert_id, RiderAlert.courier_id == courier.id, RiderAlert.kind == BREAKDOWN
        ).with_for_update()
    )
    if alert is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert not found.")
    if alert.status == "open":
        _stand_down(db, alert)
        alert.status, alert.closed_at, alert.code_cipher = "closed", datetime.now(UTC), None
        _tell_staff(
            db, f"{_name(courier)} is riding again", "The bike works. No other rider is needed.",
            alert.delivery_id, "rider_breakdown",
        )
    db.commit()


def take_over(db: Session, user: User, rescuer: Courier, alert_id: uuid.UUID, code: str) -> None:
    """The second rider types the first one's code, standing next to them."""
    from app.core.rate_limit import RateLimitRule, enforce_rate_limits_with_memory_fallback

    enforce_rate_limits_with_memory_fallback([RateLimitRule("rider:rescue", str(user.id), 20, 600)])
    seen = db.get(RiderAlert, alert_id)
    if seen is None or seen.rescue_courier_id != rescuer.id or seen.status != "open":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="There's nothing to take over.")
    first = db.get(Courier, seen.courier_id)
    step = trips.next_step(db, first)
    if step is not None:
        trips.lock_job(db, step.id)
    alert = db.scalar(
        select(RiderAlert).where(RiderAlert.id == alert_id).with_for_update().execution_options(populate_existing=True)
    )
    if alert.status != "open" or alert.rescue_courier_id != rescuer.id:
        raise _conflict("This has already been dealt with.")
    if alert.code_failed_attempts >= codes.MAX_CODE_ATTEMPTS:
        raise _conflict("Too many wrong codes. ODOS has to send you again.")
    if not codes.codes_match(codes.unseal(alert.code_cipher), code):
        alert.code_failed_attempts += 1
        db.commit()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="That code doesn't match.")
    job = _on_board(db, first)
    if not job:
        raise _conflict("There are no packages left to take over.")
    _pay_both(db, first, rescuer, alert, job)
    now = datetime.now(UTC)
    for d in job:
        d.courier_id = rescuer.id
        d.accepted_at = now
        if d.order is not None:
            d.order.courier_id = rescuer.id
        trips.record(
            db, d, "taken_over", actor_type="courier", actor_user_id=user.id,
            from_courier=str(first.id), to_courier=str(rescuer.id),
        )
    if (trip := trips.trip_of(db, job[0])) is not None:
        trip.courier_id = rescuer.id
    alert.status, alert.closed_at, alert.code_cipher = "closed", now, None
    first.is_online = False
    notify_user(
        db, first.user, kind="rider_rescue", title=f"{_name(rescuer)} has the packages",
        body="The pay for the part you did is in your wallet. Go online again when you're ready.",
        accent="success", action_label="Open", route_type="courier_home", route_target_id=str(alert.id),
    )
    for order in {d.order_id: d.order for d in job}.values():
        notify_user(
            db, order.user, kind="order_status_update", title="Another rider is bringing your order",
            body=f"{_name(first)} had bike trouble, so {_name(rescuer)} is bringing order #{order.order_number}.",
            accent="neutral", action_label="Track order", route_type="order", route_target_id=str(order.id),
        )
    db.commit()


def _pay_both(db: Session, first: Courier, rescuer: Courier, alert: RiderAlert, job: list[Delivery]) -> None:
    """Half the promised pay to the rider who began, now. The one who finishes
    gets the other half or the going rate from here, whichever is more."""
    from app.services.delivery_settlement_service import KIND_TAKEN_OVER, _credit

    promised = [float(d.rider_pay_amount or 0) for d in job]
    here = (alert.latitude, alert.longitude)
    doors = [p for d in job if (p := trips.door_pin(d))]
    far = max((road_distance_km(*here, *p) for p in doors), default=None) if None not in here else None
    going_rate = float(compute_rider_pay(resolve_zone(db, *here), far).amount or 0)
    left = max(sum(promised) / 2, going_rate)
    from app.services.distance_pricing import split_evenly

    for d, amount, share in zip(job, promised, split_evenly(left, len(job)), strict=True):
        if d.picked_up_at is not None and round(amount / 2, 2) > 0:
            _credit(
                db, d, first, round(amount / 2, 2), kind=KIND_TAKEN_OVER, title="Handed to another rider",
                event="rider_credited_handover",
            )
        if share > 0:
            d.rider_pay_amount = share


def help_view(db: Session, courier: Courier) -> dict | None:
    """What the app shows either rider while a takeover is under way."""
    alert = db.scalar(
        select(RiderAlert).where(
            RiderAlert.kind == BREAKDOWN, RiderAlert.status == "open",
            (RiderAlert.courier_id == courier.id) | (RiderAlert.rescue_courier_id == courier.id),
        ).order_by(RiderAlert.created_at.desc()).limit(1)
    )
    if alert is None:
        return None
    waiting = alert.courier_id == courier.id
    other = db.get(Courier, alert.rescue_courier_id if waiting else alert.courier_id) if (
        alert.rescue_courier_id
    ) else None
    return {
        "id": alert.id,
        "role": "waiting" if waiting else "helping",
        "other_name": _name(other) if other else None,
        "other_phone": other.user.phone_number if other else None,
        "code": codes.unseal(alert.code_cipher) if waiting else None,
        "latitude": None if waiting else alert.latitude,
        "longitude": None if waiting else alert.longitude,
    }


def close_alert(db: Session, admin: User, alert_id: uuid.UUID) -> RiderAlert:
    alert = db.scalar(select(RiderAlert).where(RiderAlert.id == alert_id).with_for_update())
    if alert is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Alert not found.")
    if alert.status == "open":
        _stand_down(db, alert)
        alert.status, alert.closed_at, alert.closed_by_user_id = "closed", datetime.now(UTC), admin.id
        alert.code_cipher = None
    db.commit()
    return alert


#: A phone that has said nothing for this long while carrying something.
SILENT_AFTER = timedelta(minutes=10)


def report_silent_riders(db: Session, now: datetime) -> None:
    """Lost phone, dead battery, or worse. ODOS is told once per silence."""
    for courier in db.scalars(
        select(Courier).where(
            Courier.vendor_id.is_(None), Courier.location_updated_at < now - SILENT_AFTER,
            Courier.id.in_(
                select(Delivery.courier_id).where(
                    Delivery.status.in_(("en_route_to_pickup", "en_route_to_customer")),
                    Delivery.updated_at < now - SILENT_AFTER,
                )
            ),
        )
    ).all():
        step = trips.next_step(db, courier)
        if step is None or db.scalar(
            select(DeliveryEvent.id).where(
                DeliveryEvent.delivery_id == step.id, DeliveryEvent.event == "rider_silent",
                DeliveryEvent.occurred_at > courier.location_updated_at,
            ).limit(1)
        ):
            continue
        trips.record(db, step, "rider_silent", actor_type="system")
        minutes = int((now - courier.location_updated_at).total_seconds() // 60)
        _tell_staff(
            db, "A rider's phone went quiet",
            f"{courier.user.full_name or 'A rider'} hasn't been seen for {minutes} minutes with order "
            f"#{step.order.order_number}. Call {courier.user.phone_number or 'them'}.",
            step.id, "rider_silent",
        )


def near(alert: RiderAlert, courier: Courier) -> float | None:
    if None in (alert.latitude, alert.longitude, courier.current_latitude, courier.current_longitude):
        return None
    return round(haversine_km(alert.latitude, alert.longitude, courier.current_latitude, courier.current_longitude), 1)
