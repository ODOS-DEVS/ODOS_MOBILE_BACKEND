"""Book the missing treasury reversals for paid order refunds (D26, BIZ-045).

Before D26 an order refund paid to the wallet, or recorded as a manual
transfer, booked nothing in the treasury. The cash left, but the vendor
liability, delivery-fee reserve and commission still showed it as held.
For every successful order refund with no linked refund_cash_out entry,
this books the reversal record_order_refund_adjustments now books at pay
time. The entries are tagged {"backfill": "BIZ-045"}, and a system event
log row is written for each one.

Existing ledger rows are never edited. Running it again does nothing,
because the entries are unique per (order_refund_id, kind).

Usage:
    python scripts/backfill_order_refund_reversals.py          # dry run
    python scripts/backfill_order_refund_reversals.py --apply
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.controllers.finance_controller import record_order_refund_adjustments  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models.order_refund import OrderRefund  # noqa: E402
from app.models.payment import PlatformLedgerEntry, PlatformTreasuryAccount  # noqa: E402
from app.services.event_log_service import record_system_event  # noqa: E402


def missing(db):
    linked = select(PlatformLedgerEntry.order_refund_id).where(
        PlatformLedgerEntry.kind == "refund_cash_out", PlatformLedgerEntry.order_refund_id.is_not(None))
    return db.scalars(
        select(OrderRefund)
        .where(OrderRefund.status == "successful", OrderRefund.id.not_in(linked))
        .order_by(OrderRefund.created_at)
    ).all()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    db = SessionLocal()
    try:
        before = db.scalar(select(PlatformTreasuryAccount))
        snapshot = lambda a: (a.current_balance, a.vendor_liability_balance, a.commission_balance, a.refunded_total)  # noqa: E731
        print("treasury before (current, liability, commission, refunded):", snapshot(before) if before else None)
        refunds = missing(db)
        print(f"{len(refunds)} refund(s) without a treasury reversal, total {sum(float(r.amount or 0) for r in refunds):.2f}")
        if not args.apply:
            db.rollback()
            return 0
        for refund in refunds:
            record_order_refund_adjustments(db, refund, backfill=True)
            record_system_event(db, event_type="treasury.correction", action="order_refund_reversal_backfilled",
                                entity_type="order_refund", entity_id=str(refund.id),
                                metadata={"amount": float(refund.amount or 0), "reference": refund.reference,
                                          "issue": "BIZ-045"}, commit=False)
        db.commit()
        after = db.scalar(select(PlatformTreasuryAccount))
        print("treasury after:", snapshot(after))
        print(f"booked reversals for {len(refunds)} refund(s); still missing: {len(missing(db))}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
