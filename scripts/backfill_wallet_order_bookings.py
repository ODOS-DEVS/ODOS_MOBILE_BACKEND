"""Book the wallet-paid orders the treasury never heard of.

Until 2026-12-30 an order paid from the ODOS wallet booked nothing: not the
money, not what was owed to its shops, not the commission. Its refunds and
payouts were booked all the same, so the treasury shows too little. For every
settled wallet order with no booking, this books what the checkout now books
when it is paid, tagged {"backfill": "wallet-orders"} with a system event.

Existing ledger rows are never edited. Running it again does nothing.

Usage:
    python scripts/backfill_wallet_order_bookings.py          # dry run
    python scripts/backfill_wallet_order_bookings.py --apply
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.controllers.finance_controller import record_payment_collection  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models import Order  # noqa: E402
from app.models.payment import PlatformLedgerEntry, PlatformTreasuryAccount  # noqa: E402
from app.services.event_log_service import record_system_event  # noqa: E402
from app.services.order_state_service import SETTLED_PAYMENT_STATUSES  # noqa: E402

BOOKED_KINDS = (
    "customer_payment_received", "vendor_liability_reserved", "vendor_delivery_fee_reserved", "platform_commission_earned",
)


def missing(db):
    booked = select(PlatformLedgerEntry.order_id).where(
        PlatformLedgerEntry.kind == "customer_payment_received", PlatformLedgerEntry.order_id.is_not(None))
    return db.scalars(
        select(Order)
        .where(Order.payment_provider == "wallet", Order.payment_status.in_(SETTLED_PAYMENT_STATUSES),
               Order.id.not_in(booked))
        .order_by(Order.created_at)
    ).all()


def balances(db):
    account = db.scalar(select(PlatformTreasuryAccount))
    return account and (account.current_balance, account.vendor_liability_balance, account.commission_balance)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    with SessionLocal() as db:
        print("treasury before (current, liability, commission):", balances(db))
        orders = missing(db)
        print(f"{len(orders)} wallet order(s) never booked, total {sum(float(o.total_amount) for o in orders):.2f}")
        for order in orders:
            record_payment_collection(db, order)
            for entry in db.scalars(select(PlatformLedgerEntry).where(
                PlatformLedgerEntry.order_id == order.id, PlatformLedgerEntry.payment_transaction_id.is_(None),
                PlatformLedgerEntry.kind.in_(BOOKED_KINDS),
            )):
                entry.metadata_json = {**(entry.metadata_json or {}), "backfill": "wallet-orders"}
            record_system_event(db, event_type="treasury.correction", action="wallet_order_backfilled",
                                entity_type="order", entity_id=str(order.id),
                                metadata={"amount": float(order.total_amount), "order_number": order.order_number},
                                commit=False)
        db.flush()
        print("treasury after:" if args.apply else "treasury would be:", balances(db))
        if args.apply:
            db.commit()
        else:
            db.rollback()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
