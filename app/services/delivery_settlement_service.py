"""Where a delivery meets the order's money.

* Which bag an ODOS rider carried (carried_delivery_for_package) -- the one
  fact both the vendor's settlement (who keeps the delivery fee) and the
  rider's credit are decided from.
* Finishing the delivery when its package completes, by any path, and paying
  the rider once (on_package_completed, credit_courier_for_delivery).

Money rules (owner decisions, delivery stage 2):
* ODOS fleet: the shop is NOT credited the package's delivery fee -- ODOS
  keeps it -- and the rider's CourierWallet is credited the frozen
  rider_pay_amount when the delivery is delivered.
* Vendor fleet: unchanged for the shop (it keeps the fee and pays its own
  rider). No ODOS wallet credit; rider pay is informational.
* A trip that failed through the customer (nobody there, wrong address): the
  ODOS rider gets a share of that trip's pay once the shop confirms the
  package is back. Nothing for one the rider damaged or gave up.
* No frozen pay (no zone matched): no credit, a `pay_missing` DeliveryEvent,
  counted on the admin overview.

Idempotency mirrors vendor settlement exactly: lock the wallet, then look for
an existing credit, and a partial unique index on (courier_id, delivery_id,
kind) stands behind the look.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    Courier,
    CourierWallet,
    CourierWalletTransaction,
    Delivery,
    DeliveryEvent,
    DeliveryStatus,
    Order,
    OrderPackage,
    User,
)
from app.services.finance_math import round_money

logger = logging.getLogger(__name__)

S = DeliveryStatus

KIND_DELIVERY_SETTLEMENT = "delivery_settlement"
KIND_FAILED_TRIP = "failed_trip"

#: Delivery.failed_trip_review
REVIEW_PENDING, REVIEW_PAID, REVIEW_REFUSED = "pending", "paid", "refused"
FLEET_ODOS = "odos"


def package_for_delivery(db: Session, delivery: Delivery) -> OrderPackage | None:
    """The bag this delivery carries: the order's package from the delivery's
    store (the only package on the single-shop orders ODOS delivers)."""
    from app.services.order_package_service import ensure_packages

    order = delivery.order or db.get(Order, delivery.order_id)
    if order is None:
        return None
    packages = ensure_packages(db, order)
    for package in packages:
        if delivery.vendor_id and package.store_id == delivery.vendor_id:
            return package
    live = [p for p in packages if p.vendor_status != "cancelled"]
    return live[0] if len(live) == 1 else None


def carried_delivery_for_package(
    db: Session, order: Order, package: OrderPackage
) -> Delivery | None:
    """The delivery whose rider actually collected this bag, if any: the
    latest one for the order and the bag's store with a pickup on record that
    wasn't cancelled. One the rider brought back doesn't count: whoever sends
    the bag out again earns that trip."""
    stmt = (
        select(Delivery)
        .where(
            Delivery.order_id == order.id,
            Delivery.picked_up_at.is_not(None),
            Delivery.status.not_in((S.CANCELLED.value, S.RETURNED.value)),
        )
        .order_by(Delivery.picked_up_at.desc())
    )
    if package.store_id:
        stmt = stmt.where(Delivery.vendor_id == package.store_id)
    return db.scalars(stmt.limit(1)).first()


#: The customer wasn't there to take it: not the rider's doing, nor the shop's.
CUSTOMER_SIDE_REASONS = frozenset({"customer_unavailable", "address_not_found", "customer_refused"})

#: The rider still has the package, with no handover to come unless they try again.
_NOT_ARRIVING = frozenset(
    {S.DELIVERY_FAILED.value, S.RETURN_REQUIRED.value, S.RETURNING_TO_VENDOR.value}
)


def is_coming_back(db: Session, order: Order, package: OrderPackage) -> bool:
    """The rider failed to deliver this bag and is taking it back, so nobody can
    have received it."""
    delivery = carried_delivery_for_package(db, order, package)
    return delivery is not None and delivery.status in _NOT_ARRIVING


def handover_is_failing(db: Session, order: Order, package: OrderPackage) -> bool:
    """is_coming_back, or the rider is at the door with nobody to take it. The
    shopper's silence means nothing then, though they can still confirm it."""
    delivery = carried_delivery_for_package(db, order, package)
    return delivery is not None and (
        delivery.status in _NOT_ARRIVING or delivery.status == S.CUSTOMER_UNAVAILABLE.value
    )


def returned_delivery(db: Session, order: Order, package: OrderPackage) -> Delivery | None:
    """The delivery that brought this bag back, while the bag is on the shop's
    shelf. None once it is out again."""
    if package.delivery_status != "rescheduled":
        return None
    stmt = (
        select(Delivery)
        .where(
            Delivery.order_id == order.id,
            Delivery.picked_up_at.is_not(None),
            Delivery.status != S.CANCELLED.value,
        )
        .order_by(Delivery.picked_up_at.desc())
    )
    if package.store_id:
        stmt = stmt.where(Delivery.vendor_id == package.store_id)
    delivery = db.scalars(stmt.limit(1)).first()
    if delivery is None or delivery.status != S.RETURNED.value:
        return None
    # Sent out again since, by the shop itself.
    if package.dispatched_at and package.dispatched_at > delivery.picked_up_at + timedelta(minutes=1):
        return None
    return delivery


def returned_deliveries(db: Session, order: Order) -> list[Delivery]:
    """One per live bag when every one of them is back at its shop, else none."""
    live = [p for p in (getattr(order, "packages", None) or []) if (p.vendor_status or "") != "cancelled"]
    back = [returned_delivery(db, order, p) for p in live]
    return back if all(back) else []


def odos_still_has_it(db: Session, order: Order, package: OrderPackage) -> bool:
    """An ODOS rider collected this bag and nothing says it was handed over: no
    code, no word from the shopper. Two days of silence is what a stolen package
    sounds like too, so it pays nobody. ODOS is told instead
    (delivery_watch_service), and the shopper or support can still complete it."""
    delivery = carried_delivery_for_package(db, order, package)
    return delivery is not None and delivery.fleet == FLEET_ODOS and delivery.status != S.DELIVERED.value


def odos_carried(db: Session, order: Order, package: OrderPackage) -> bool:
    delivery = carried_delivery_for_package(db, order, package)
    return delivery is not None and delivery.fleet == FLEET_ODOS


# --------------------------------------------------------------------------
# Rider wallet
# --------------------------------------------------------------------------


def lock_courier_wallet(db: Session, courier_id: uuid.UUID) -> CourierWallet:
    """Row-lock (creating on first use) -- the same insert-or-nothing then
    lock dance as _lock_vendor_wallet, for the same race (BIZ-034)."""
    lock = (
        select(CourierWallet).where(CourierWallet.courier_id == courier_id).with_for_update()
        # A caller may have read it before waiting for the lock.
        .execution_options(populate_existing=True)
    )
    wallet = db.scalar(lock)
    if wallet is not None:
        return wallet
    db.execute(
        pg_insert(CourierWallet)
        .values(id=uuid.uuid4(), courier_id=courier_id, currency="GHS")
        .on_conflict_do_nothing(index_elements=["courier_id"])
    )
    return db.scalar(lock)


def _has_event(db: Session, delivery: Delivery, event: str) -> bool:
    return bool(
        db.scalar(
            select(DeliveryEvent.id)
            .where(DeliveryEvent.delivery_id == delivery.id, DeliveryEvent.event == event)
            .limit(1)
        )
    )


def _credit_of(
    db: Session, delivery: Delivery, kind: str, *, courier_id: uuid.UUID | None = None
) -> CourierWalletTransaction | None:
    query = select(CourierWalletTransaction).where(
        CourierWalletTransaction.delivery_id == delivery.id, CourierWalletTransaction.kind == kind
    )
    if courier_id is not None:
        query = query.where(CourierWalletTransaction.courier_id == courier_id)
    return db.scalar(query)


def settlement_for_delivery(db: Session, delivery: Delivery) -> CourierWalletTransaction | None:
    return _credit_of(db, delivery, KIND_DELIVERY_SETTLEMENT)


def _credit(
    db: Session, delivery: Delivery, courier: Courier, amount: float, *, kind: str, title: str, event: str
) -> CourierWalletTransaction | None:
    """Put money in the rider's wallet, once per delivery and kind. A package
    that changes hands can keep two riders waiting, or be handed over twice:
    each is paid for their own part."""
    # Lock, then look (D22): a credit committed by a request we waited on is
    # visible after the lock. The unique index backs it up.
    wallet = lock_courier_wallet(db, courier.id)
    if _credit_of(db, delivery, kind, courier_id=courier.id if kind in PAID_TO_EACH_RIDER else None) is not None:
        return None

    wallet.available_balance = round_money(float(wallet.available_balance or 0) + amount)
    wallet.lifetime_earnings = round_money(float(wallet.lifetime_earnings or 0) + amount)
    order = delivery.order or db.get(Order, delivery.order_id)
    credit = CourierWalletTransaction(
        wallet_id=wallet.id,
        courier_id=courier.id,
        order_id=delivery.order_id,
        delivery_id=delivery.id,
        kind=kind,
        title=f"{title} · order #{order.order_number}" if order else title,
        amount=amount,
        balance_after=wallet.available_balance,
    )
    db.add(credit)
    db.add(
        DeliveryEvent(
            delivery_id=delivery.id,
            event=event,
            from_status=delivery.status,
            to_status=delivery.status,
            actor_type="system",
            context={"amount": f"{amount:.2f}", "courier_id": str(courier.id)},
        )
    )
    db.flush()
    return credit


def failed_trip_pay(db: Session, delivery: Delivery) -> float | None:
    """What the rider gets for bringing this package back, or None. They must
    have been at the customer's: a trip that never got there isn't one."""
    if delivery.fleet != FLEET_ODOS or delivery.rider_pay_amount is None or delivery.courier_id is None:
        return None
    if delivery.arrived_at_customer_at is None or delivery.failure_reason not in CUSTOMER_SIDE_REASONS:
        return None
    courier = db.get(Courier, delivery.courier_id)
    if courier is None or courier.vendor_id is not None:
        return None
    amount = round_money(float(delivery.rider_pay_amount) * settings.failed_trip_pay_percent / 100)
    return amount if amount > 0 else None


#: How near the customer's pin counts as being there, on top of what the phone
#: says it might be off by.
ARRIVED_WITHIN_M = 400
ARRIVAL_POSITION_AGE = timedelta(minutes=5)


def _metres_away(courier: Courier, latitude: float | None, longitude: float | None) -> int | None:
    from app.services.delivery_zone_service import haversine_km

    here = (courier.current_latitude, courier.current_longitude)
    taken = courier.location_updated_at
    if None in (*here, latitude, longitude, taken) or datetime.now(UTC) - taken > ARRIVAL_POSITION_AGE:
        return None
    away = haversine_km(*here, latitude, longitude) * 1000 - min(courier.location_accuracy or 0, 200)
    return max(0, round(away))


def note_arrival(delivery: Delivery, courier: Courier) -> None:
    """How far from the customer's pin the phone was when the rider tapped
    "I've arrived". The tap alone proves nothing."""
    away = _metres_away(courier, delivery.dropoff_latitude, delivery.dropoff_longitude)
    if away is not None:
        delivery.arrival_distance_m = away


def failed_trip_needs_review(db: Session, delivery: Delivery) -> bool:
    """Whether a person should look before this trip is paid: the phone wasn't
    seen at the address, or the same order has paid for a failed trip before.
    Otherwise a rider alone, or with a shopper, could earn by never delivering."""
    if delivery.arrival_distance_m is None or delivery.arrival_distance_m > ARRIVED_WITHIN_M:
        return True
    paid_before = (
        select(CourierWalletTransaction.id)
        .join(Delivery, Delivery.id == CourierWalletTransaction.delivery_id)
        .where(
            CourierWalletTransaction.order_id == delivery.order_id,
            CourierWalletTransaction.kind == KIND_FAILED_TRIP,
            Delivery.id != delivery.id,
        )
    )
    if delivery.trip_id is not None:
        # Packages from two shops, brought back on one trip, are one failed trip.
        paid_before = paid_before.where(Delivery.trip_id.is_distinct_from(delivery.trip_id))
    return bool(db.scalar(paid_before.limit(1)))


def credit_courier_for_failed_trip(db: Session, delivery: Delivery) -> CourierWalletTransaction | None:
    """Pay for a trip the customer's side ended, once the shop has the package."""
    amount = failed_trip_pay(db, delivery) if delivery.status == S.RETURNED.value else None
    if amount is None:
        return None
    if delivery.failed_trip_review is None and failed_trip_needs_review(db, delivery):
        delivery.failed_trip_review = REVIEW_PENDING
    if delivery.failed_trip_review not in (None, REVIEW_PAID):
        return None
    return _credit(
        db, delivery, db.get(Courier, delivery.courier_id), amount,
        kind=KIND_FAILED_TRIP, title="Returned package", event="rider_credited_failed_trip",
    )


def credit_courier_for_delivery(db: Session, delivery: Delivery) -> CourierWalletTransaction | None:
    """Pay the ODOS rider who delivered this, once. Returns the new credit, or
    None when nothing was (or should be) credited."""
    if delivery.status != S.DELIVERED.value or delivery.courier_id is None:
        return None
    courier = db.get(Courier, delivery.courier_id)
    if courier is None:
        return None
    if delivery.fleet != FLEET_ODOS or courier.vendor_id is not None:
        # The shop pays its own riders; rider pay is informational here.
        return None
    if delivery.rider_pay_amount is None:
        if not _has_event(db, delivery, "pay_missing"):
            db.add(
                DeliveryEvent(
                    delivery_id=delivery.id,
                    event="pay_missing",
                    from_status=delivery.status,
                    to_status=delivery.status,
                    actor_type="system",
                    context={"reason": "No delivery zone priced this run, so no rider pay was frozen."},
                )
            )
        return None

    amount = round_money(float(delivery.rider_pay_amount))
    if amount <= 0:
        return None

    credit = _credit(
        db, delivery, courier, amount, kind=KIND_DELIVERY_SETTLEMENT, title="Delivery", event="rider_credited"
    )
    if credit is None:
        return None
    if delivery.trip_id is None:
        tell_rider_earned(db, [delivery])
    return credit


def tell_rider_earned(db: Session, deliveries: list[Delivery]) -> None:
    """One message for one visit, however many packages were in it."""
    first = deliveries[0]
    if _has_event(db, first, "rider_told_earned"):
        return
    credits = [c for d in deliveries if (c := settlement_for_delivery(db, d)) is not None]
    courier = db.get(Courier, first.courier_id) if first.courier_id else None
    if not credits or courier is None:
        return
    amount = round_money(sum(c.amount for c in credits))
    order = first.order or db.get(Order, first.order_id)
    db.add(
        DeliveryEvent(
            delivery_id=first.id, event="rider_told_earned", from_status=first.status,
            to_status=first.status, actor_type="system",
        )
    )
    try:
        from app.services.delivery_notifications import notify_user

        notify_user(
            db,
            db.get(User, courier.user_id),
            kind="courier_earning",
            title=f"You earned GH₵{amount:.2f}",
            body=(
                f"Order #{order.order_number} delivered. GH₵{amount:.2f} is in your ODOS wallet."
                if order
                else f"GH₵{amount:.2f} is in your ODOS wallet."
            ),
            icon="wallet-outline",
            accent="success",
            action_label="View earnings",
            route_type="courier_earnings",
            route_target_id=str(first.id),
        )
    except Exception:
        logger.exception("Could not tell courier %s about a credit", courier.id)


#: A shop that keeps a rider standing. Free for ten minutes, then paid for every
#: five begun, up to a limit so nobody is better off waiting than riding.
KIND_WAITING, KIND_WASTED, KIND_TAKEN_OVER = "waiting", "wasted_trip", "taken_over"
PAID_TO_EACH_RIDER = frozenset({KIND_WAITING, KIND_TAKEN_OVER})
WAIT_FREE, WAIT_STEP = timedelta(minutes=10), timedelta(minutes=5)
WAIT_PAY, WAIT_PAY_MOST = 1.0, 10.0


def waiting_pay(arrived_at: datetime | None, until: datetime) -> float:
    late = (until - arrived_at) - WAIT_FREE if arrived_at else timedelta(0)
    if late <= timedelta(0):
        return 0.0
    return min(-(-late // WAIT_STEP) * WAIT_PAY, WAIT_PAY_MOST)


def _was_at_the_shop(delivery: Delivery) -> bool:
    return delivery.pickup_distance_m is not None and delivery.pickup_distance_m <= ARRIVED_WITHIN_M


def _odos_rider(db: Session, delivery: Delivery) -> Courier | None:
    courier = db.get(Courier, delivery.courier_id) if delivery.courier_id else None
    return courier if courier is not None and courier.vendor_id is None and delivery.fleet == FLEET_ODOS else None


def credit_waiting_time(db: Session, delivery: Delivery) -> CourierWalletTransaction | None:
    """Only when the phone really was at the shop, and once per stop: one wait
    for three packages is one wait."""
    courier = _odos_rider(db, delivery)
    amount = waiting_pay(delivery.arrived_at_pickup_at, datetime.now(UTC))
    if courier is None or amount <= 0 or not _was_at_the_shop(delivery):
        return None
    if delivery.trip_id is not None and db.scalar(
        select(CourierWalletTransaction.id)
        .join(Delivery, Delivery.id == CourierWalletTransaction.delivery_id)
        .where(
            Delivery.trip_id == delivery.trip_id, Delivery.vendor_id == delivery.vendor_id,
            CourierWalletTransaction.kind == KIND_WAITING, CourierWalletTransaction.courier_id == courier.id,
        )
        .limit(1)
    ):
        return None
    return _credit(
        db, delivery, courier, amount, kind=KIND_WAITING, title="Waiting time", event="rider_credited_waiting"
    )


def credit_wasted_trip(db: Session, delivery: Delivery) -> CourierWalletTransaction | None:
    """The rider was standing in the shop when it was called off."""
    courier = _odos_rider(db, delivery)
    if courier is None or delivery.rider_pay_amount is None or not _was_at_the_shop(delivery):
        return None
    amount = round_money(float(delivery.rider_pay_amount) * settings.failed_trip_pay_percent / 100)
    if amount <= 0:
        return None
    credit = _credit(
        db, delivery, courier, amount, kind=KIND_WASTED, title="Called off at the shop",
        event="rider_credited_wasted_trip",
    )
    if credit is not None:
        from app.services.delivery_notifications import notify_user

        notify_user(
            db, db.get(User, courier.user_id), kind="courier_earning", title=f"You earned GH₵{amount:.2f}",
            body=(
                f"Order #{delivery.order.order_number} was called off while you were at the shop. "
                f"GH₵{amount:.2f} for the trip is in your ODOS wallet."
            ),
            icon="wallet-outline", accent="success", action_label="View earnings", route_type="courier_earnings",
            route_target_id=str(delivery.id),
        )
    return credit


def extra_pay(db: Session, delivery: Delivery) -> float:
    """What this rider got for this delivery beside its own pay: time spent
    waiting at the shop, or a trip there for nothing."""
    from sqlalchemy import func

    return round_money(
        float(
            db.scalar(
                select(func.coalesce(func.sum(CourierWalletTransaction.amount), 0)).where(
                    CourierWalletTransaction.delivery_id == delivery.id,
                    CourierWalletTransaction.courier_id == delivery.courier_id,
                    CourierWalletTransaction.kind.in_((KIND_WAITING, KIND_WASTED)),
                )
            )
        )
    )


def note_shop_arrival(delivery: Delivery, courier: Courier) -> None:
    delivery.pickup_distance_m = _metres_away(courier, delivery.pickup_latitude, delivery.pickup_longitude)


def mark_delivered(db: Session, delivery: Delivery, *, counts: bool = True) -> None:
    """Book-keeping every path to DELIVERED shares (once per delivery: the
    transition into DELIVERED can only happen once)."""
    from app.services import delivery_codes

    delivery_codes.end_dropoff_attempt(db, delivery, outcome="succeeded")
    if delivery.courier_id and counts:
        courier = db.get(Courier, delivery.courier_id)
        if courier is not None:
            courier.total_deliveries = int(courier.total_deliveries or 0) + 1


_ACTOR_TYPES = {"customer": "customer", "admin": "admin", "courier": "courier"}


def on_package_completed(
    db: Session,
    order: Order,
    package: OrderPackage,
    *,
    confirmation_method: str,
    actor_role: str,
    actor_id: uuid.UUID | None,
) -> None:
    """Called from delivery_lifecycle_service._complete_package for every
    completion. Finishes the ODOS delivery that carried the bag (if it is not
    already finished) and credits the rider. Never raises: a rider-credit
    problem must not strand a package or unwind the vendor's settlement."""
    from app.services.delivery_state_machine import apply_transition, can_apply

    try:
        delivery = carried_delivery_for_package(db, order, package)
        if delivery is None:
            return
        if delivery.status != S.DELIVERED.value:
            if not can_apply("confirm_received", delivery.status):
                logger.warning(
                    "Package %s completed while its delivery %s is %s; left for the returns flow.",
                    package.id, delivery.id, delivery.status,
                )
                return
            apply_transition(
                db,
                delivery,
                "confirm_received",
                actor_type=_ACTOR_TYPES.get(actor_role, "system"),
                actor_user_id=actor_id,
                context={"confirmation_method": confirmation_method},
            )
            mark_delivered(db, delivery)
        with db.begin_nested():
            credit_courier_for_delivery(db, delivery)
        if delivery.trip_id is not None and actor_role != "courier":
            from app.services import trip_service

            tell_rider_earned(db, [delivery])
            trip_service.close_if_over(db, trip_service.trip_of(db, delivery))
        from app.services.delivery_notifications import tell_vendor_delivered

        tell_vendor_delivered(db, delivery)
    except Exception:
        logger.exception("Could not finish the delivery for package %s", package.id)


def pay_missing_count(db: Session) -> int:
    from sqlalchemy import func

    return int(
        db.scalar(
            select(func.count(func.distinct(DeliveryEvent.delivery_id)))
            .join(Delivery, Delivery.id == DeliveryEvent.delivery_id)
            .where(DeliveryEvent.event == "pay_missing", Delivery.rider_pay_amount.is_(None))
        )
        or 0
    )


def credited_at(db: Session, delivery: Delivery) -> datetime | None:
    credit = settlement_for_delivery(db, delivery)
    return credit.created_at if credit else None

