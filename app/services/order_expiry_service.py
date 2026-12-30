"""Close out orders nobody paid for, and finish cancellations left in limbo.

Two jobs that run together because they are the same problem seen from either
end: an order whose payment never resolved. One lapses it and puts the stock
back; the other finishes a cancellation that was held waiting for the provider
to speak.

Both are idempotent and both work in bounded batches. The sweep is driven by a
partial index on `(status, created_at) WHERE status = 'pending_payment'`, so it
touches the handful of unpaid orders rather than scanning the table.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import Order, User
from app.models.payment import PaymentTransaction
from app.services import order_state_service as st
from app.services.negotiation_service import give_back_agreements
from app.services.order_timeline_service import record_order_status_event

logger = logging.getLogger(__name__)

ORDER_EXPIRY_INTERVAL_SECONDS = 300

#: Attempts still waiting on the shopper when the window closes.
OPEN_ATTEMPT_STATUSES = ("initialized", "pending")
#: What they become. Reconciliation keeps asking the gateway about these, so
#: money that lands late is still found and refunded.
EXPIRED_ATTEMPT = "expired"

#: Never sweep more than this in one pass, so a backlog cannot turn into a
#: single enormous transaction.
BATCH_LIMIT = 200


def _notify(db: Session, order: Order, *, kind: str, title: str, body: str) -> None:
    from app.controllers.notification_controller import create_notification_event

    user = db.get(User, order.user_id)
    if not user:
        return
    try:
        create_notification_event(
            db,
            user,
            kind=kind,
            title=title,
            body=body,
            icon="time-outline",
            accent="warning",
            action_label="View order",
            route_type="order",
            route_target_id=str(order.id),
        )
    except Exception:
        logger.exception("Failed to notify %s about order %s", order.user_id, order.id)


def _release_stock(db: Session, order: Order) -> None:
    """Give back what this lapsed order reserved -- exactly that, once.

    Before reservations existed an unpaid order had taken nothing, yet this
    added every line back, so each abandoned checkout created stock (BIZ-001).
    The reservation service knows what the order holds.
    """
    from app.services.order_reservation_service import release_order_inventory

    release_order_inventory(db, order, note=f"Order #{order.order_number} expired unpaid")


def lapse_unpaid_order(db: Session, order: Order, *, note: str) -> bool:
    """Close one unpaid order and give back everything it held. False if it moved on first."""
    # Conditional update: another worker, or a payment landing this instant,
    # must not find the order swept out from under it.
    moved = db.execute(
        update(Order)
        .where(Order.id == order.id, Order.status == st.ORDER_PENDING_PAYMENT)
        .values(
            status=st.ORDER_EXPIRED,
            payment_status=st.PAYMENT_EXPIRED,
            progress=0,
            tracking_eta=None,
        )
    )
    if moved.rowcount != 1:
        return False

    db.execute(
        update(PaymentTransaction)
        .where(
            PaymentTransaction.order_id == order.id,
            PaymentTransaction.status.in_(OPEN_ATTEMPT_STATUSES),
        )
        .values(
            status=EXPIRED_ATTEMPT,
            gateway_response="Payment window closed; the order expired.",
        )
    )
    _release_stock(db, order)
    give_back_agreements(db, order)
    record_order_status_event(db, order, status="payment_expired", actor_role="system", note=note)
    db.commit()
    return True


def expire_unpaid_orders(db: Session | None = None) -> int:
    """Lapse unpaid orders past the payment window. Returns how many moved.

    The window is the hold (decision D13, BIZ-026). Orders used to be skipped
    while their payment transaction was pending, but every checkout creates a
    pending transaction, so an abandoned checkout held its stock for good
    (seen live: one unpaid order holding a product's entire stock). Now the
    order lapses on time and its open attempts are marked `expired`. If money
    does land later -- a slow mobile-money prompt -- reconciliation and the
    webhook still see the attempt, and the late-payment path records it and
    refunds it in full (`_refund_payment_for_closed_order`).
    """
    owns_session = db is None
    db = db or SessionLocal()
    try:
        window = timedelta(minutes=max(1, int(settings.order_payment_window_minutes)))
        cutoff = datetime.now(UTC) - window

        candidates = list(
            db.scalars(
                select(Order)
                .options(selectinload(Order.items))
                .where(
                    Order.status == st.ORDER_PENDING_PAYMENT,
                    Order.created_at <= cutoff,
                )
                .limit(BATCH_LIMIT)
            ).all()
        )

        expired = 0
        for order in candidates:
            if not lapse_unpaid_order(db, order, note="Payment was not completed within the allowed window"):
                continue

            _notify(
                db,
                order,
                kind="order_payment_expired",
                title="Order expired",
                body=(
                    f"Order #{order.order_number} expired because payment wasn't completed. "
                    "Nothing was charged — you can order again any time."
                ),
            )
            db.commit()
            expired += 1

        if expired:
            logger.info("Expired %s unpaid orders", expired)
        return expired
    finally:
        if owns_session:
            db.close()


def resolve_held_cancellations(db: Session | None = None) -> int:
    """Finish cancellations that were waiting on the payment provider.

    These are the requests taken while a payment was in flight. Once the
    transaction reaches a definite state the answer follows from it: a failed
    payment means cancel with nothing to refund, a successful one means cancel
    and open a refund. Until then the request stays held, which is the honest
    position rather than a guess.
    """
    owns_session = db is None
    db = db or SessionLocal()
    try:
        from app.controllers.order_cancellation_controller import _finalise_cancellation

        held = list(
            db.scalars(
                select(Order)
                .options(selectinload(Order.items))
                .where(
                    Order.cancellation_status == st.CANCEL_REQUESTED,
                    Order.status == st.ORDER_PENDING_PAYMENT,
                )
                .limit(BATCH_LIMIT)
            ).all()
        )

        resolved = 0
        for order in held:
            txn = db.scalar(
                select(PaymentTransaction).where(PaymentTransaction.order_id == order.id)
            )
            if txn is not None and txn.status == "pending":
                continue  # provider still has not spoken

            actor = db.get(User, order.cancellation_requested_by) if order.cancellation_requested_by else None
            if actor is None:
                actor = db.get(User, order.user_id)
            if actor is None:
                continue

            # Mirror whatever the provider settled on before closing the order,
            # so the record says what actually happened to the money.
            if txn is not None and txn.status == "paid":
                order.payment_status = st.PAYMENT_PAID
            elif txn is not None:
                order.payment_status = st.PAYMENT_FAILED
            db.flush()

            _finalise_cancellation(db, order, actor_role="system", decided_by=actor)
            resolved += 1

        if resolved:
            logger.info("Resolved %s held cancellations", resolved)
        return resolved
    finally:
        if owns_session:
            db.close()


def process_order_lifecycle_maintenance() -> None:
    """The scheduled entry point for both sweeps."""
    expire_unpaid_orders()
    resolve_held_cancellations()
