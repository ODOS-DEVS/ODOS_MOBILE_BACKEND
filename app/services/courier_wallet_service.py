"""Rider earnings, the rider's ODOS wallet, and rider payouts.

The withdrawal flow mirrors the vendor one in wallet_controller exactly --
lock the wallet, check the minimum and the balance, move the amount from
available to pending (the hold), write a `withdrawal_requested` ledger row,
alert the payouts admins -- with two deliberate differences:

* No real transfer. There is no Paystack recipient for riders yet; an admin
  sends the MoMo payment by hand and records its reference when marking the
  request paid.
* No SMS and no email to admins in this stage (staging SMS reaches real
  phones). The admin alert is an in-app notification to everyone who can
  reach payouts.

The admin decisions use the vendor flow's permission split: deciding
(`payouts.approve`) and paying (`payouts.process`) are different jobs.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.phone import normalize_ghana_phone
from app.models import (
    Courier,
    CourierWallet,
    CourierWalletTransaction,
    CourierWithdrawalRequest,
    Delivery,
    DeliveryStatus,
    User,
)
from app.models.courier import COURIER_SUSPENDED
from app.services.delivery_settlement_service import (
    KIND_FAILED_TRIP,
    KIND_TAKEN_OVER,
    KIND_WAITING,
    KIND_WASTED,
    lock_courier_wallet,
)
from app.services.finance_math import round_money
from app.services.money_text import cedis
from app.services.payout_sender import current_payer, may_pay, require_payer, tell_payer

logger = logging.getLogger(__name__)

PERIODS = ("day", "week", "month")
NETWORK_LABELS = {"mtn": "MTN MoMo", "telecel": "Telecel Cash", "airteltigo": "AirtelTigo Money"}
RECLAIMABLE = ("pending", "approved")


# --------------------------------------------------------------------------
# Earnings
# --------------------------------------------------------------------------


def _day_start(day: date) -> datetime:
    # Ghana runs on UTC all year, so a UTC day is the rider's day.
    return datetime.combine(day, time.min, tzinfo=UTC)


def today_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    today = (now or datetime.now(UTC)).date()
    return _day_start(today), _day_start(today + timedelta(days=1))


def period_bounds(period: str, now: datetime | None = None) -> tuple[date, date]:
    """Inclusive first and last day of the current day / week (Mon-Sun) /
    month."""
    today = (now or datetime.now(UTC)).date()
    if period == "day":
        return today, today
    if period == "week":
        start = today - timedelta(days=today.weekday())
        return start, start + timedelta(days=6)
    if period == "month":
        start = today.replace(day=1)
        next_month = (start + timedelta(days=32)).replace(day=1)
        return start, next_month - timedelta(days=1)
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail="Use period=day, week or month.",
    )


#: Paid beside deliveries.
EXTRA_PAY_KINDS = (KIND_FAILED_TRIP, KIND_WAITING, KIND_WASTED, KIND_TAKEN_OVER)


def _bonus(delivery: Delivery) -> float:
    breakdown = delivery.rider_pay_breakdown or {}
    try:
        return float(breakdown.get("bonus") or 0)
    except (TypeError, ValueError):
        return 0.0


def earnings_between(
    db: Session, courier: Courier, start: datetime, end: datetime
) -> tuple[float, float, int, dict[date, tuple[float, int]]]:
    """(total pay, of which bonus, deliveries, per-day) for runs this rider
    delivered in [start, end). Uses the pay frozen on each delivery, so it is
    the same figure for ODOS riders (credited to their wallet) and a shop's
    own riders (paid by the shop; shown for information)."""
    rows = db.scalars(
        select(Delivery).where(
            Delivery.courier_id == courier.id,
            Delivery.status == DeliveryStatus.DELIVERED.value,
            Delivery.delivered_at >= start,
            Delivery.delivered_at < end,
        )
    ).all()
    total = bonus = 0.0
    per_day: dict[date, tuple[float, int]] = {}
    visits: set[tuple] = set()
    for delivery in rows:
        pay = float(delivery.rider_pay_amount or 0)
        total += pay
        bonus += _bonus(delivery) if delivery.rider_pay_amount is not None else 0.0
        day = delivery.delivered_at.astimezone(UTC).date()
        amount, count = per_day.get(day, (0.0, 0))
        # Three packages at one door are one delivery.
        first = (delivery.order_id, day) not in visits
        visits.add((delivery.order_id, day))
        per_day[day] = (amount + pay, count + first)
    # Failed trips, waiting and handed-over runs pay too, but aren't deliveries.
    trips = db.scalars(
        select(CourierWalletTransaction).where(
            CourierWalletTransaction.courier_id == courier.id,
            CourierWalletTransaction.kind.in_(EXTRA_PAY_KINDS),
            CourierWalletTransaction.created_at >= start,
            CourierWalletTransaction.created_at < end,
        )
    ).all()
    for trip in trips:
        total += float(trip.amount)
        day = trip.created_at.astimezone(UTC).date()
        amount, count = per_day.get(day, (0.0, 0))
        per_day[day] = (amount + float(trip.amount), count)
    return round_money(total), round_money(bonus), len(visits), per_day


def wallet_summary(db: Session, courier: Courier) -> dict:
    wallet = db.scalar(select(CourierWallet).where(CourierWallet.courier_id == courier.id))
    balance = round_money(float(wallet.available_balance or 0)) if wallet else 0.0
    pending = round_money(float(wallet.pending_withdrawal_balance or 0)) if wallet else 0.0
    return {
        "balance": balance,
        # Riders have no return window to wait out: what is in the wallet can
        # be withdrawn.
        "withdrawable": max(balance, 0.0),
        "pending_withdrawals": pending,
        "minimum_withdrawal": float(settings.courier_withdrawal_minimum),
    }


def earnings(db: Session, courier: Courier, period: str):
    from app.schemas.courier import CourierEarningsRead, EarningsPoint, WalletSummary

    first, last = period_bounds(period)
    total, bonus, deliveries, per_day = earnings_between(
        db, courier, _day_start(first), _day_start(last + timedelta(days=1))
    )
    series = []
    day = first
    while day <= last:
        amount, count = per_day.get(day, (0.0, 0))
        series.append(EarningsPoint(date=day, amount=round_money(amount), deliveries=count))
        day += timedelta(days=1)

    if courier.vendor_id:
        note = "Your shop pays you for its deliveries. These figures are for your records."
    else:
        note = (
            f"Withdraw to MoMo from GH₵{float(settings.courier_withdrawal_minimum):.2f}. "
            "ODOS reviews and pays withdrawals within 1–2 working days."
        )
    return CourierEarningsRead(
        period=period,
        from_=first,
        to=last,
        total=total,
        delivery_pay=round_money(total - bonus),
        bonus=bonus,
        tips=0,
        deliveries=deliveries,
        online_minutes=None,
        series=series,
        wallet=WalletSummary(**wallet_summary(db, courier)),
        next_payout_note=note,
    )


# --------------------------------------------------------------------------
# Wallet ledger
# --------------------------------------------------------------------------


def _page(db: Session, stmt, limit: int, offset: int):
    limit = max(1, min(int(limit or 20), 100))
    offset = max(0, int(offset or 0))
    rows = list(db.scalars(stmt.offset(offset).limit(limit + 1)).all())
    return rows[:limit], len(rows) > limit


def wallet_transactions(db: Session, courier: Courier, *, limit: int, offset: int):
    from app.schemas.courier import CourierWalletTransactionPage, CourierWalletTransactionRead

    rows, has_more = _page(
        db,
        select(CourierWalletTransaction)
        .where(CourierWalletTransaction.courier_id == courier.id)
        .order_by(CourierWalletTransaction.created_at.desc(), CourierWalletTransaction.id.desc()),
        limit,
        offset,
    )
    paid_for = {t.delivery_id for t in rows if t.delivery_id}
    shops = dict(db.execute(select(Delivery.id, Delivery.pickup_name).where(Delivery.id.in_(paid_for))).all())
    return CourierWalletTransactionPage(
        items=[
            CourierWalletTransactionRead(
                id=t.id,
                kind=t.kind,
                amount=round_money(t.amount),
                delivery_id=t.delivery_id,
                shop=shops.get(t.delivery_id),
                note=t.title,
                created_at=t.created_at,
            )
            for t in rows
        ],
        has_more=has_more,
    )


# --------------------------------------------------------------------------
# Withdrawals (rider side)
# --------------------------------------------------------------------------


def mask_number(value: str | None) -> str:
    digits = (value or "").strip()
    if len(digits) <= 4:
        return digits
    return f"{'•' * (len(digits) - 4)}{digits[-4:]}"


def serialize_withdrawal(request: CourierWithdrawalRequest):
    from app.schemas.courier import CourierWithdrawalRead

    return CourierWithdrawalRead(
        id=request.id,
        status=request.status,
        amount=round_money(request.amount),
        network=request.payout_provider_code,
        momo_number_masked=mask_number(request.payout_account_number),
        account_name=request.payout_account_name,
        admin_note=request.admin_note,
        reference=request.payout_reference,
        reviewed_at=request.reviewed_at,
        paid_at=request.paid_at,
        created_at=request.created_at,
    )


def list_withdrawals(db: Session, courier: Courier, *, limit: int, offset: int):
    from app.schemas.courier import CourierWithdrawalPage

    rows, has_more = _page(
        db,
        select(CourierWithdrawalRequest)
        .where(CourierWithdrawalRequest.courier_id == courier.id)
        .order_by(CourierWithdrawalRequest.created_at.desc(), CourierWithdrawalRequest.id.desc()),
        limit,
        offset,
    )
    return CourierWithdrawalPage(items=[serialize_withdrawal(r) for r in rows], has_more=has_more)


def _alert_payout_admins(db: Session, rider: User, request: CourierWithdrawalRequest) -> None:
    from app.controllers.notification_controller import create_notification_event
    from app.core.admin_permissions import list_admins_with_feature

    for admin in list_admins_with_feature(db, "payouts"):
        try:
            create_notification_event(
                db,
                admin,
                kind="admin_rider_withdrawal",
                title="Rider payout requested",
                body=(
                    f"{rider.full_name or 'A rider'} asked for {cedis(float(request.amount))} to "
                    f"{NETWORK_LABELS.get(request.payout_provider_code or '', 'MoMo')}. "
                    "Review it under Delivery › Rider payouts."
                ),
                icon="cash-outline",
                accent="neutral",
                action_label="Review payout",
                route_type="admin_rider_payout",
                route_target_id=str(request.id),
            )
        except Exception:
            logger.exception("Could not alert admin %s about a rider payout", admin.id)


#: When the day's earnings go out to riders who asked for that.
CASH_OUT_HOUR = 20


def cash_out_for_the_day(db: Session, now: datetime | None = None) -> int:
    """The same request a rider would make by hand, to the number they last used.
    Once a day: a rider with one waiting isn't given a second."""
    now = now or datetime.now(UTC)
    if now.hour < CASH_OUT_HOUR:
        return 0
    from app.schemas.courier import CourierWithdrawalCreate

    asked_today = select(CourierWithdrawalRequest.courier_id).where(
        (CourierWithdrawalRequest.created_at >= _day_start(now.date())) | (CourierWithdrawalRequest.status == "pending")
    )
    sent = 0
    for courier, wallet, user in db.execute(
        select(Courier, CourierWallet, User)
        .join(CourierWallet, CourierWallet.courier_id == Courier.id).join(User, User.id == Courier.user_id)
        .where(
            Courier.auto_cashout.is_(True), Courier.vendor_id.is_(None), Courier.status != COURIER_SUSPENDED,
            CourierWallet.available_balance >= settings.courier_withdrawal_minimum,
            CourierWallet.payout_account_number.is_not(None), Courier.id.not_in(asked_today),
        )
    ).all():
        try:
            create_withdrawal(
                db, user, courier,
                CourierWithdrawalCreate(
                    amount=round_money(wallet.available_balance), momo_number=wallet.payout_account_number,
                    network=wallet.payout_provider_code,
                ),
            )
            sent += 1
        except Exception:
            db.rollback()
            logger.exception("Could not cash out rider %s", courier.id)
    return sent


def create_withdrawal(db: Session, user: User, courier: Courier, payload):
    if courier.vendor_id is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your shop pays you for its deliveries, so there is no ODOS balance to withdraw.",
        )
    momo_number = normalize_ghana_phone(payload.momo_number)
    # Locked across check-and-move, as the vendor flow does, so two requests
    # in parallel cannot both spend the same balance.
    wallet = lock_courier_wallet(db, courier.id)
    amount = round_money(payload.amount)
    minimum = float(settings.courier_withdrawal_minimum)
    if amount < minimum:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Withdrawals must be at least {cedis(minimum)}.",
        )
    if amount > float(wallet.available_balance or 0):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You do not have enough available balance for that withdrawal.",
        )

    wallet.available_balance = round_money(float(wallet.available_balance or 0) - amount)
    wallet.pending_withdrawal_balance = round_money(
        float(wallet.pending_withdrawal_balance or 0) + amount
    )
    account_name = (user.full_name or "").strip() or "ODOS rider"
    wallet.payout_method_type = "mobile_money"
    wallet.payout_account_name = account_name
    wallet.payout_account_number = momo_number
    wallet.payout_provider = NETWORK_LABELS[payload.network]
    wallet.payout_provider_code = payload.network

    request = CourierWithdrawalRequest(
        wallet_id=wallet.id,
        courier_id=courier.id,
        status="pending",
        amount=amount,
        payout_method_type="mobile_money",
        payout_account_name=account_name,
        payout_account_number=momo_number,
        payout_provider=NETWORK_LABELS[payload.network],
        payout_provider_code=payload.network,
    )
    db.add(request)
    db.flush()
    db.add(
        CourierWalletTransaction(
            wallet_id=wallet.id,
            courier_id=courier.id,
            withdrawal_request_id=request.id,
            kind="withdrawal_requested",
            title="Withdrawal requested",
            amount=-amount,
            balance_after=wallet.available_balance,
        )
    )
    from app.controllers.notification_controller import create_notification_event

    create_notification_event(
        db,
        user,
        kind="withdrawal_requested",
        title="We have your withdrawal request",
        body=(
            f"ODOS is checking your {cedis(amount)} withdrawal before sending it."
            if courier.status != COURIER_SUSPENDED
            else f"We have your request for {cedis(amount)}. Your account is suspended, so ODOS checks it "
            "before paying. The money is still yours."
        ),
        icon="cash-outline",
        accent="neutral",
        action_label="View earnings",
        route_type="courier_earnings",
        route_target_id=str(request.id),
    )
    _alert_payout_admins(db, user, request)
    db.commit()
    db.refresh(request)
    return serialize_withdrawal(request)


# --------------------------------------------------------------------------
# Admin: rider payouts
# --------------------------------------------------------------------------


def _admin_item(db: Session, request: CourierWithdrawalRequest, *, admin: User, show_number: bool):
    from app.schemas.admin_delivery import RiderPayoutItem, RiderPayoutWallet, RiderRef

    courier = db.get(Courier, request.courier_id)
    rider = db.get(User, courier.user_id) if courier else None
    wallet = db.get(CourierWallet, request.wallet_id)
    reviewer = db.get(User, request.reviewed_by_user_id) if request.reviewed_by_user_id else None
    return RiderPayoutItem(
        id=request.id,
        status=request.status,
        amount=round_money(request.amount),
        currency=wallet.currency if wallet else "GHS",
        rider=RiderRef(
            courier_id=request.courier_id,
            full_name=rider.full_name if rider else None,
            phone_number=rider.phone_number if rider else None,
        ),
        rider_suspended_reason=(
            (courier.suspended_reason or "Suspended") if courier and courier.status == "suspended" else None
        ),
        network=request.payout_provider_code,
        account_name=request.payout_account_name,
        momo_number_masked=mask_number(request.payout_account_number),
        momo_number=request.payout_account_number if show_number else None,
        admin_note=request.admin_note,
        reference=request.payout_reference,
        paid_from_ending=request.paid_from_ending,
        you_pay=bool(
            show_number and courier and courier.user_id != admin.id
            and may_pay(current_payer(db)[0], admin, courier.user_id)
        ),
        reviewed_by_name=reviewer.full_name if reviewer else None,
        reviewed_at=request.reviewed_at,
        paid_at=request.paid_at,
        created_at=request.created_at,
        updated_at=request.updated_at,
        wallet=RiderPayoutWallet(
            available_balance=round_money(wallet.available_balance or 0) if wallet else 0,
            pending_withdrawal_balance=round_money(wallet.pending_withdrawal_balance or 0) if wallet else 0,
            lifetime_earnings=round_money(wallet.lifetime_earnings or 0) if wallet else 0,
            total_withdrawn=round_money(wallet.total_withdrawn or 0) if wallet else 0,
        ),
    )


def admin_list_payouts(
    db: Session, admin: User, *, status_: str | None, limit: int, offset: int
):
    from app.schemas.admin_delivery import AdminDeliveryPage, RiderPayoutItem
    from app.services.admin_rbac import has_permission

    stmt = select(CourierWithdrawalRequest)
    if status_:
        stmt = stmt.where(CourierWithdrawalRequest.status == status_)
    total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    stmt = stmt.order_by(
        CourierWithdrawalRequest.created_at.desc(), CourierWithdrawalRequest.id.desc()
    )
    rows = list(db.scalars(stmt.offset(offset).limit(limit + 1)).all())
    show_number = has_permission(db, admin, "payouts.process")
    return AdminDeliveryPage[RiderPayoutItem](
        items=[_admin_item(db, r, admin=admin, show_number=show_number) for r in rows[:limit]],
        has_more=len(rows) > limit,
        total=total,
    )


def pending_payout_count(db: Session) -> int:
    return int(
        db.scalar(
            select(func.count(CourierWithdrawalRequest.id)).where(
                CourierWithdrawalRequest.status == "pending"
            )
        )
        or 0
    )


def _lock_request(db: Session, request_id: uuid.UUID) -> CourierWithdrawalRequest:
    request = db.scalar(
        select(CourierWithdrawalRequest)
        .where(CourierWithdrawalRequest.id == request_id)
        .with_for_update()
    )
    if request is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payout request not found.")
    return request


def _owner_id(db: Session, request: CourierWithdrawalRequest) -> uuid.UUID | None:
    courier = db.get(Courier, request.courier_id)
    return courier.user_id if courier else None


def _not_your_own(db: Session, admin: User, request: CourierWithdrawalRequest) -> None:
    courier = db.get(Courier, request.courier_id)
    if courier is not None and courier.user_id == admin.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This is your own payout. Another administrator has to handle it.",
        )


def _tell_rider(db: Session, request: CourierWithdrawalRequest, title: str, body: str, accent: str) -> None:
    from app.services.delivery_notifications import notify_user

    courier = db.get(Courier, request.courier_id)
    if courier is None:
        return
    notify_user(
        db,
        db.get(User, courier.user_id),
        kind="withdrawal_updated",
        title=title,
        body=body,
        icon="cash-outline",
        accent=accent,
        action_label="View earnings",
        route_type="courier_earnings",
        route_target_id=str(request.id),
    )


def _audit(db: Session, admin: User, action: str, request: CourierWithdrawalRequest, before: str, **extra) -> None:
    from app.services.event_log_service import record_admin_event

    record_admin_event(
        db,
        admin_user=admin,
        event_type="delivery",
        action=action,
        entity_type="courier_withdrawal_request",
        entity_id=str(request.id),
        metadata={
            "courier_id": str(request.courier_id),
            "amount": float(request.amount),
            **{k: v for k, v in extra.items() if v is not None},
        },
        before_state={"status": before},
        after_state={"status": request.status},
        commit=False,
    )


def _suspended(db: Session, request: CourierWithdrawalRequest) -> bool:
    courier = db.get(Courier, request.courier_id)
    return courier is not None and courier.status == COURIER_SUSPENDED


def admin_approve(db: Session, admin: User, request_id: uuid.UUID, note: str | None = None):
    request = _lock_request(db, request_id)
    _not_your_own(db, admin, request)
    if request.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only a pending payout can be approved (this one is {request.status}).",
        )
    # What a rider earned stays theirs. While they're suspended it waits for
    # someone to say, in writing, why it can go out.
    if _suspended(db, request) and not (note or "").strip():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This rider is suspended. Add a note saying why the payout can go out.",
        )
    before = request.status
    request.status = "approved"
    request.admin_note = note or request.admin_note
    request.reviewed_by_user_id = admin.id
    request.reviewed_at = datetime.now(UTC)
    _audit(db, admin, "delivery.payout_approve", request, before, note=note)
    _tell_rider(
        db, request, "Withdrawal approved",
        f"Your {cedis(float(request.amount))} withdrawal is approved and awaiting payout.", "success",
    )
    tell_payer(
        db, admin, owner_id=_owner_id(db, request), route="admin_rider_payout", target=str(request.id),
        body=f"Send {cedis(float(request.amount))} to {request.payout_account_name}, then mark it as paid.",
    )
    db.commit()
    return _admin_item(db, request, admin=admin, show_number=_shows_number(db, admin))


def admin_reject(db: Session, admin: User, request_id: uuid.UUID, reason: str):
    request = _lock_request(db, request_id)
    if request.status not in RECLAIMABLE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only a pending or approved payout can be rejected (this one is {request.status}).",
        )
    before = request.status
    wallet = db.scalar(
        select(CourierWallet).where(CourierWallet.id == request.wallet_id).with_for_update()
    )
    already = db.scalar(
        select(CourierWalletTransaction.id).where(
            CourierWalletTransaction.courier_id == request.courier_id,
            CourierWalletTransaction.withdrawal_request_id == request.id,
            CourierWalletTransaction.kind == "withdrawal_rejected",
        )
    )
    if already is None:
        wallet.pending_withdrawal_balance = round_money(
            float(wallet.pending_withdrawal_balance or 0) - float(request.amount)
        )
        wallet.available_balance = round_money(float(wallet.available_balance or 0) + float(request.amount))
        db.add(
            CourierWalletTransaction(
                wallet_id=wallet.id,
                courier_id=request.courier_id,
                withdrawal_request_id=request.id,
                kind="withdrawal_rejected",
                title="Withdrawal request declined",
                amount=float(request.amount),
                balance_after=wallet.available_balance,
            )
        )
    request.status = "rejected"
    request.admin_note = reason
    request.paid_at = None
    request.reviewed_by_user_id = admin.id
    request.reviewed_at = datetime.now(UTC)
    _audit(db, admin, "delivery.payout_reject", request, before, reason=reason)
    _tell_rider(
        db, request, "Withdrawal declined",
        f"Your {cedis(float(request.amount))} withdrawal was declined: {reason} "
        "The money is back in your wallet.",
        "warning",
    )
    db.commit()
    return _admin_item(db, request, admin=admin, show_number=_shows_number(db, admin))


def admin_mark_paid(db: Session, admin: User, request_id: uuid.UUID, reference: str):
    request = _lock_request(db, request_id)
    if request.status not in RECLAIMABLE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Only a pending or approved payout can be marked paid (this one is {request.status}).",
        )
    _not_your_own(db, admin, request)
    sent_from = require_payer(db, admin, _owner_id(db, request))
    if request.status == "pending" and _suspended(db, request):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This rider is suspended. Approve the payout with a note before you send it.",
        )
    before = request.status
    wallet = db.scalar(
        select(CourierWallet).where(CourierWallet.id == request.wallet_id).with_for_update()
    )
    # Same guard as the vendor flow's payout_shortfall: never pay out more
    # than was earned.
    earned = round_money(float(wallet.lifetime_earnings or 0))
    paid = round_money(float(wallet.total_withdrawn or 0))
    if round_money(paid + float(request.amount)) > earned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"This payout is more than the rider has earned (earned {earned:.2f}, "
                f"paid {paid:.2f}). Reject it and ask the rider to request again."
            ),
        )
    wallet.pending_withdrawal_balance = round_money(
        float(wallet.pending_withdrawal_balance or 0) - float(request.amount)
    )
    wallet.total_withdrawn = round_money(paid + float(request.amount))
    from app.controllers.finance_controller import record_rider_payout_paid

    record_rider_payout_paid(
        db, request_id=request.id, name=request.payout_account_name, amount=round_money(float(request.amount))
    )
    request.status = "paid"
    request.payout_reference = reference
    request.paid_from_ending = sent_from
    request.paid_at = datetime.now(UTC)
    request.reviewed_by_user_id = admin.id
    request.reviewed_at = request.paid_at
    _audit(db, admin, "delivery.payout_mark_paid", request, before, reference=reference)
    _tell_rider(
        db, request, "Withdrawal paid",
        f"Your {cedis(float(request.amount))} withdrawal has been sent to your MoMo (ref {reference}).",
        "success",
    )
    db.commit()
    return _admin_item(db, request, admin=admin, show_number=_shows_number(db, admin))


def _shows_number(db: Session, admin: User) -> bool:
    from app.services.admin_rbac import has_permission

    return has_permission(db, admin, "payouts.process")
