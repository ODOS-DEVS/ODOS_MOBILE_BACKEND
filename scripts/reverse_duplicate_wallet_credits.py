"""Book audited reversals against duplicate wallet credits (D22, BIZ-040/041).

Before D22, parallel requests could credit a wallet more than once for one
booking. Migration q9r0s1 gave the idempotency key to the earliest credit of
each event, so a duplicate is a credit of a keyed kind whose key is NULL
while an earlier keyed row exists for the same booking.

For each duplicate this script books a reversal: a new transaction of a
distinct kind, with a negative amount and its own unique key, and lowers the
wallet balance by the same amount. It also writes a system event log entry.
The original rows are never changed or deleted. Running it again does
nothing, because each reversal key is unique.

Usage:
    python scripts/reverse_duplicate_wallet_credits.py                 # dry run
    python scripts/reverse_duplicate_wallet_credits.py --apply --only-email-domain local.odos.market

--only-email-domain is required with --apply. It limits the correction to
those accounts; on the local stack that means the QA accounts.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.core.database import SessionLocal  # noqa: E402
from app.models import (  # noqa: E402
    CustomerWallet,
    CustomerWalletTransaction,
    User,
    VendorWallet,
    VendorWalletTransaction,
)
from app.models.service import Booking  # noqa: E402
from app.services import wallet_idempotency  # noqa: E402
from app.services.event_log_service import record_system_event  # noqa: E402

CUSTOMER_REVERSAL_KIND = "debit_duplicate_refund_reversal"
VENDOR_REVERSAL_KIND = "duplicate_earning_reversal"


def _money(value) -> float:
    return round(float(value or 0) + 0.0, 2)


def customer_duplicates(db):
    rows = db.scalars(
        select(CustomerWalletTransaction)
        .where(
            CustomerWalletTransaction.kind == "credit_booking_refund",
            CustomerWalletTransaction.idempotency_key.is_(None),
        )
        .order_by(CustomerWalletTransaction.created_at)
    ).all()
    for row in rows:
        booking_id = (row.metadata_json or {}).get("booking_id")
        if not booking_id:
            continue
        keyed = db.scalar(
            select(CustomerWalletTransaction.id).where(
                CustomerWalletTransaction.idempotency_key == wallet_idempotency.booking_refund(booking_id)
            )
        )
        if keyed and keyed != row.id:
            yield row, booking_id


def vendor_duplicates(db):
    rows = db.scalars(
        select(VendorWalletTransaction)
        .where(
            VendorWalletTransaction.kind == "booking_earning",
            VendorWalletTransaction.idempotency_key.is_(None),
            VendorWalletTransaction.booking_id.is_not(None),
        )
        .order_by(VendorWalletTransaction.created_at)
    ).all()
    for row in rows:
        keyed = db.scalar(
            select(VendorWalletTransaction.id).where(
                VendorWalletTransaction.idempotency_key == wallet_idempotency.booking_earning(row.booking_id)
            )
        )
        if keyed and keyed != row.id:
            yield row, str(row.booking_id)


def _already_reversed(db, model, original_id) -> bool:
    return db.scalar(
        select(model.id).where(model.idempotency_key == wallet_idempotency.duplicate_reversal(original_id))
    ) is not None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--only-email-domain")
    args = parser.parse_args()
    if args.apply and not args.only_email_domain:
        parser.error("--apply needs --only-email-domain")

    db = SessionLocal()
    try:
        total = 0
        for row, booking_id in list(customer_duplicates(db)):
            user = db.get(User, row.user_id)
            booking = db.get(Booking, booking_id)
            label = f"customer {user.email if user else row.user_id} {booking.booking_number if booking else booking_id} {_money(row.amount)}"
            if args.only_email_domain and not (user and user.email.endswith("@" + args.only_email_domain)):
                print("skip (domain)", label)
                continue
            if _already_reversed(db, CustomerWalletTransaction, row.id):
                print("already reversed", label)
                continue
            print(("REVERSE " if args.apply else "would reverse ") + label)
            if not args.apply:
                continue
            wallet = db.scalar(select(CustomerWallet).where(CustomerWallet.id == row.wallet_id).with_for_update())
            amount = _money(row.amount)
            wallet.available_balance = _money(wallet.available_balance - amount)
            wallet.lifetime_refunds = _money(wallet.lifetime_refunds - amount)
            db.add(CustomerWalletTransaction(
                wallet_id=wallet.id, user_id=row.user_id, kind=CUSTOMER_REVERSAL_KIND,
                idempotency_key=wallet_idempotency.duplicate_reversal(row.id),
                title=f"Correction: duplicate refund for booking {booking.booking_number if booking else booking_id}",
                amount=-amount, balance_after=wallet.available_balance,
                metadata_json={"booking_id": booking_id, "reverses_transaction_id": str(row.id),
                               "reason": "D22 duplicate credit from parallel requests (BIZ-040)"},
            ))
            record_system_event(db, event_type="wallet.correction", action="duplicate_credit_reversed",
                                entity_type="customer_wallet_transaction", entity_id=str(row.id),
                                metadata={"amount": amount, "booking_id": booking_id, "issue": "BIZ-040"},
                                commit=False)
            total += 1

        for row, booking_id in list(vendor_duplicates(db)):
            user = db.get(User, row.vendor_user_id)
            booking = db.get(Booking, booking_id)
            label = f"vendor {user.email if user else row.vendor_user_id} {booking.booking_number if booking else booking_id} {_money(row.amount)}"
            if args.only_email_domain and not (user and user.email.endswith("@" + args.only_email_domain)):
                print("skip (domain)", label)
                continue
            if _already_reversed(db, VendorWalletTransaction, row.id):
                print("already reversed", label)
                continue
            print(("REVERSE " if args.apply else "would reverse ") + label)
            if not args.apply:
                continue
            wallet = db.scalar(select(VendorWallet).where(VendorWallet.id == row.wallet_id).with_for_update())
            amount = _money(row.amount)
            commission = _money(row.commission_amount)
            wallet.available_balance = _money(wallet.available_balance - amount)
            wallet.lifetime_earnings = _money(wallet.lifetime_earnings - amount)
            wallet.total_commission = _money(wallet.total_commission - commission)
            db.add(VendorWalletTransaction(
                wallet_id=wallet.id, vendor_user_id=row.vendor_user_id, booking_id=row.booking_id,
                kind=VENDOR_REVERSAL_KIND,
                idempotency_key=wallet_idempotency.duplicate_reversal(row.id),
                title=f"Correction: duplicate earning for booking {booking.booking_number if booking else booking_id}",
                amount=-amount, gross_amount=-_money(row.gross_amount), commission_amount=-commission,
                balance_after=wallet.available_balance,
            ))
            record_system_event(db, event_type="wallet.correction", action="duplicate_credit_reversed",
                                entity_type="vendor_wallet_transaction", entity_id=str(row.id),
                                metadata={"amount": amount, "booking_id": booking_id, "issue": "BIZ-041"},
                                commit=False)
            total += 1

        if args.apply:
            db.commit()
            print(f"booked {total} reversal(s)")
        else:
            db.rollback()
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
