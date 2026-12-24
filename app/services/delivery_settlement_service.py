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
* No frozen pay (no zone matched): no credit, a `pay_missing` DeliveryEvent,
  counted on the admin overview.

Idempotency mirrors vendor settlement exactly: lock the wallet, then look for
an existing credit, and a partial unique index on (courier_id, delivery_id,
kind) stands behind the look.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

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
    wasn't cancelled."""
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
    return db.scalars(stmt.limit(1)).first()


def odos_carried(db: Session, order: Order, package: OrderPackage) -> bool:
    delivery = carried_delivery_for_package(db, order, package)
    return delivery is not None and delivery.fleet == FLEET_ODOS


# --------------------------------------------------------------------------
# Rider wallet
# --------------------------------------------------------------------------


def lock_courier_wallet(db: Session, courier_id: uuid.UUID) -> CourierWallet:
    """Row-lock (creating on first use) -- the same insert-or-nothing then
    lock dance as _lock_vendor_wallet, for the same race (BIZ-034)."""
    lock = select(CourierWallet).where(CourierWallet.courier_id == courier_id).with_for_update()
    wallet = db.scalar(lock)
    if wallet is not None:
        return wallet
    db.execute(
        pg_insert(CourierWallet)
        .values(id=uuid.uuid4(), courier_id=courier_id, currency="GHS")
        .on_conflict_do_nothing(index_elements=["courier_id"])
    )
    return db.scalar(lock.execution_options(populate_existing=True))


def _has_event(db: Session, delivery: Delivery, event: str) -> bool:
    return bool(
        db.scalar(
            select(DeliveryEvent.id)
            .where(DeliveryEvent.delivery_id == delivery.id, DeliveryEvent.event == event)
            .limit(1)
        )
    )


def settlement_for_delivery(db: Session, delivery: Delivery) -> CourierWalletTransaction | None:
    return db.scalar(
        select(CourierWalletTransaction).where(
            CourierWalletTransaction.delivery_id == delivery.id,
            CourierWalletTransaction.kind == KIND_DELIVERY_SETTLEMENT,
        )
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

    # Lock, then look (D22): a credit committed by a request we waited on is
    # visible after the lock. The unique index backs it up.
    wallet = lock_courier_wallet(db, courier.id)
    if settlement_for_delivery(db, delivery) is not None:
        return None

    wallet.available_balance = round_money(float(wallet.available_balance or 0) + amount)
    wallet.lifetime_earnings = round_money(float(wallet.lifetime_earnings or 0) + amount)
    order = delivery.order or db.get(Order, delivery.order_id)
    credit = CourierWalletTransaction(
        wallet_id=wallet.id,
        courier_id=courier.id,
        order_id=delivery.order_id,
        delivery_id=delivery.id,
        kind=KIND_DELIVERY_SETTLEMENT,
        title=f"Delivery · order #{order.order_number}" if order else "Delivery",
        amount=amount,
        balance_after=wallet.available_balance,
    )
    db.add(credit)
    db.add(
        DeliveryEvent(
            delivery_id=delivery.id,
            event="rider_credited",
            from_status=delivery.status,
            to_status=delivery.status,
            actor_type="system",
            context={"amount": f"{amount:.2f}", "courier_id": str(courier.id)},
        )
    )
    db.flush()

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
            route_target_id=str(delivery.id),
        )
    except Exception:
        logger.exception("Could not tell courier %s about a credit", courier.id)
    return credit


def mark_delivered(db: Session, delivery: Delivery) -> None:
    """Book-keeping every path to DELIVERED shares (once per delivery: the
    transition into DELIVERED can only happen once)."""
    from app.services import delivery_codes

    delivery_codes.end_dropoff_attempt(db, delivery, outcome="succeeded")
    if delivery.courier_id:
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

