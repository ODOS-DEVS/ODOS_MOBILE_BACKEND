from __future__ import annotations

import uuid

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.core.admin_pagination import paginate_scalars
from app.core.auth import require_admin
from app.models import (
    Order,
    PaymentTransaction,
    PlatformLedgerEntry,
    PlatformTreasuryAccount,
    ReturnRequest,
    User,
    VendorWallet,
    VendorWithdrawalRequest,
)
from app.schemas.pagination import AdminPageRead
from app.schemas.payment import (
    AdminFinanceOverviewRead,
    AdminPaymentTransactionRead,
    AdminPlatformLedgerEntryRead,
)
from app.services.finance_math import (
    amount_from_subunit,
    return_reversal_breakdown,
    round_money,
    vendor_allocation_map,
)
from app.services.order_state_service import SETTLED_PAYMENT_STATUSES


def get_or_create_platform_treasury_account(
    db: Session,
    *,
    currency: str = "GHS",
) -> PlatformTreasuryAccount:
    def _hydrate_from_legacy_wallets(
        account: PlatformTreasuryAccount,
    ) -> PlatformTreasuryAccount:
        vendor_liability_balance = round_money(
            db.scalar(
                select(
                    func.coalesce(
                        func.sum(
                            VendorWallet.available_balance
                            + VendorWallet.pending_withdrawal_balance
                        ),
                        0,
                    )
                )
            )
            or 0
        )
        commission_balance = round_money(
            db.scalar(select(func.coalesce(func.sum(VendorWallet.total_commission), 0)))
            or 0
        )
        if vendor_liability_balance <= 0 and commission_balance <= 0:
            return account

        account.vendor_liability_balance = vendor_liability_balance
        account.commission_balance = commission_balance
        account.current_balance = round_money(
            vendor_liability_balance + commission_balance
        )
        account.gross_collected_total = round_money(account.current_balance)
        return account

    # Locked: every caller of this function goes on to read-modify-write the
    # account's balances, and there's exactly one row per currency, so an
    # unlocked read here would let two concurrent webhook/payout events race
    # on the same treasury balance and silently drop one of the updates.
    account = db.scalar(
        select(PlatformTreasuryAccount)
        .where(PlatformTreasuryAccount.currency == currency)
        .with_for_update()
    )
    if account:
        if (
            account.current_balance == 0
            and account.vendor_liability_balance == 0
            and account.commission_balance == 0
            and not db.scalar(
                select(PlatformLedgerEntry.id).where(
                    PlatformLedgerEntry.treasury_account_id == account.id
                )
            )
        ):
            _hydrate_from_legacy_wallets(account)
        return account

    account = PlatformTreasuryAccount(currency=currency)
    _hydrate_from_legacy_wallets(account)
    db.add(account)
    db.flush()
    return account


def _create_ledger_entry(
    db: Session,
    account: PlatformTreasuryAccount,
    *,
    kind: str,
    direction: str,
    title: str,
    description: str | None,
    amount: float,
    order_id: uuid.UUID | None = None,
    payment_transaction_id: uuid.UUID | None = None,
    return_request_id: uuid.UUID | None = None,
    vendor_withdrawal_request_id: uuid.UUID | None = None,
    order_refund_id: uuid.UUID | None = None,
    metadata: dict | None = None,
) -> PlatformLedgerEntry:
    entry = PlatformLedgerEntry(
        treasury_account_id=account.id,
        kind=kind,
        direction=direction,
        title=title,
        description=description,
        amount=round_money(amount),
        current_balance_after=round_money(account.current_balance),
        vendor_liability_balance_after=round_money(account.vendor_liability_balance),
        commission_balance_after=round_money(account.commission_balance),
        order_id=order_id,
        payment_transaction_id=payment_transaction_id,
        return_request_id=return_request_id,
        vendor_withdrawal_request_id=vendor_withdrawal_request_id,
        order_refund_id=order_refund_id,
        metadata_json=metadata,
    )
    db.add(entry)
    db.flush()
    return entry


def record_payment_collection(
    db: Session,
    order: Order,
    payment_transaction: PaymentTransaction | None = None,
    *,
    processor_fee_amount: float = 0.0,
) -> PlatformTreasuryAccount:
    """Book a paid order: what came in, what is owed to its shops, what ODOS keeps.

    Without a payment transaction the shopper paid from their ODOS wallet. That
    money left the treasury when it was refunded to the wallet, or never entered
    it, so it comes in here just as a gateway payment does.
    """
    account = get_or_create_platform_treasury_account(
        db, currency=payment_transaction.currency if payment_transaction else "GHS"
    )
    existing_entry = db.scalar(
        select(PlatformLedgerEntry.id).where(
            PlatformLedgerEntry.payment_transaction_id == payment_transaction.id
            if payment_transaction
            else PlatformLedgerEntry.order_id == order.id,
            PlatformLedgerEntry.kind == "customer_payment_received",
        )
    )
    if existing_entry:
        return account

    transaction_id = payment_transaction.id if payment_transaction else None
    payment_reference = payment_transaction.reference if payment_transaction else order.payment_reference
    voucher_store_id = None
    if order.voucher_id:
        from app.models import Voucher

        voucher = db.get(Voucher, order.voucher_id)
        if voucher and voucher.scope == "store" and voucher.store_id:
            voucher_store_id = voucher.store_id
    allocations = vendor_allocation_map(order, voucher_store_id=voucher_store_id)
    vendor_net_total = round_money(
        sum(allocation["net_amount"] for allocation in allocations.values())
    )
    commission_total = round_money(
        sum(allocation["commission_amount"] for allocation in allocations.values())
    )
    gross_amount = round_money(order.total_amount)
    fee_amount = round_money(processor_fee_amount)

    account.current_balance = round_money(account.current_balance + gross_amount)
    account.gross_collected_total = round_money(
        account.gross_collected_total + gross_amount
    )
    _create_ledger_entry(
        db,
        account,
        kind="customer_payment_received",
        direction="credit",
        title=f"Customer payment received for order #{order.order_number}",
        description="Paystack charge confirmed successfully." if payment_transaction else "Paid from the shopper's ODOS wallet.",
        amount=gross_amount,
        order_id=order.id,
        payment_transaction_id=transaction_id,
        metadata={
            "payment_reference": payment_reference,
            "order_number": order.order_number,
        },
    )

    if fee_amount > 0:
        account.current_balance = round_money(account.current_balance - fee_amount)
        account.processor_fee_total = round_money(
            account.processor_fee_total + fee_amount
        )
        _create_ledger_entry(
            db,
            account,
            kind="processor_fee_recorded",
            direction="debit",
            title=f"Processor fee recorded for order #{order.order_number}",
            description="Paystack processor fee deducted from collected funds.",
            amount=fee_amount,
            order_id=order.id,
            payment_transaction_id=transaction_id,
            metadata={
                "payment_reference": payment_reference,
                "order_number": order.order_number,
            },
        )

    if vendor_net_total > 0:
        account.vendor_liability_balance = round_money(
            account.vendor_liability_balance + vendor_net_total
        )
        _create_ledger_entry(
            db,
            account,
            kind="vendor_liability_reserved",
            direction="credit",
            title=f"Vendor settlement reserved for order #{order.order_number}",
            description="Vendor funds are now held in treasury until payout.",
            amount=vendor_net_total,
            order_id=order.id,
            payment_transaction_id=transaction_id,
            metadata={
                "payment_reference": payment_reference,
                "vendor_count": len(allocations),
            },
        )

    # Delivery fees are paid on to the vendors who carry their own packages
    # (wallet settlement adds them after commission), so they are vendor
    # liability too. Never booked before: the ledger's liability fell short of
    # what vendor wallets were credited by exactly the delivery fees, and the
    # fees sat in the platform's own balance (BIZ-028, D11).
    delivery_liability = round_money(
        sum(
            float(package.delivery_fee or 0)
            for package in (getattr(order, "packages", None) or [])
            if package.vendor_user_id
        )
    )
    if delivery_liability > 0:
        account.vendor_liability_balance = round_money(
            account.vendor_liability_balance + delivery_liability
        )
        _create_ledger_entry(
            db,
            account,
            kind="vendor_delivery_fee_reserved",
            direction="credit",
            title=f"Vendor delivery fees reserved for order #{order.order_number}",
            description="Delivery fees owed to the vendors who deliver their own packages.",
            amount=delivery_liability,
            order_id=order.id,
            payment_transaction_id=transaction_id,
            metadata={
                "payment_reference": payment_reference,
                "order_number": order.order_number,
            },
        )

    if commission_total > 0:
        account.commission_balance = round_money(
            account.commission_balance + commission_total
        )
        _create_ledger_entry(
            db,
            account,
            kind="platform_commission_earned",
            direction="credit",
            title=f"Platform commission earned on order #{order.order_number}",
            description="ODOS commission recognized from the verified payment.",
            amount=commission_total,
            order_id=order.id,
            payment_transaction_id=transaction_id,
            metadata={
                "payment_reference": payment_reference,
                "order_number": order.order_number,
            },
        )

    return account


def record_booking_payment_collection(
    db: Session,
    booking,
    payment_transaction: PaymentTransaction,
    *,
    processor_fee_amount: float,
) -> PlatformTreasuryAccount:
    """Book a verified service payment into the same treasury as an order.

    The sibling of `record_payment_collection`, kept separate rather than
    generalised because the two derive their split differently and conflating
    them would make both harder to audit. An order fans out across several
    vendors via `vendor_allocation_map`; a booking has exactly one provider,
    and its commission was frozen onto the row when the booking was agreed —
    so a later change to the platform rate cannot restate what the provider
    was promised for work already done.

    Partial payments are handled honestly: a deposit recognises only the
    proportion of commission and vendor liability it actually covers, so the
    books never show money the platform has not collected.
    """

    existing_entry = db.scalar(
        select(PlatformLedgerEntry.id).where(
            PlatformLedgerEntry.payment_transaction_id == payment_transaction.id,
            PlatformLedgerEntry.kind == "customer_payment_received",
        )
    )
    if existing_entry:
        # A retried webhook or a second verify of the same transaction. The
        # money was already booked; saying so again would double the balance.
        return get_or_create_platform_treasury_account(
            db, currency=payment_transaction.currency
        )

    account = get_or_create_platform_treasury_account(
        db, currency=payment_transaction.currency
    )

    gross_amount = round_money(amount_from_subunit(payment_transaction.amount_subunit))
    fee_amount = round_money(processor_fee_amount)

    # Split this instalment in the same ratio as the booking as a whole. A
    # 30% deposit recognises 30% of the commission, not all of it.
    total = round_money(booking.total_amount) or gross_amount
    share = (gross_amount / total) if total > 0 else 1.0
    commission_total = round_money(booking.commission_amount * share)
    vendor_net_total = round_money(gross_amount - commission_total)

    reference_label = f"booking #{booking.booking_number}"

    account.current_balance = round_money(account.current_balance + gross_amount)
    account.gross_collected_total = round_money(
        account.gross_collected_total + gross_amount
    )
    _create_ledger_entry(
        db,
        account,
        kind="customer_payment_received",
        direction="credit",
        title=f"Customer payment received for {reference_label}",
        description="Service booking payment confirmed.",
        amount=gross_amount,
        payment_transaction_id=payment_transaction.id,
        metadata={
            "payment_reference": payment_transaction.reference,
            "booking_number": booking.booking_number,
            "booking_id": str(booking.id),
            "purpose": payment_transaction.purpose,
        },
    )

    if fee_amount > 0:
        account.current_balance = round_money(account.current_balance - fee_amount)
        account.processor_fee_total = round_money(account.processor_fee_total + fee_amount)
        _create_ledger_entry(
            db,
            account,
            kind="processor_fee_recorded",
            direction="debit",
            title=f"Processor fee recorded for {reference_label}",
            description="Processor fee deducted from collected funds.",
            amount=fee_amount,
            payment_transaction_id=payment_transaction.id,
            metadata={
                "payment_reference": payment_transaction.reference,
                "booking_number": booking.booking_number,
            },
        )

    if vendor_net_total > 0:
        account.vendor_liability_balance = round_money(
            account.vendor_liability_balance + vendor_net_total
        )
        _create_ledger_entry(
            db,
            account,
            kind="vendor_liability_reserved",
            direction="credit",
            title=f"Provider settlement reserved for {reference_label}",
            description="Provider funds are held in treasury until the service completes.",
            amount=vendor_net_total,
            payment_transaction_id=payment_transaction.id,
            metadata={
                "payment_reference": payment_transaction.reference,
                "booking_number": booking.booking_number,
                "store_id": booking.store_id,
            },
        )

    if commission_total > 0:
        account.commission_balance = round_money(
            account.commission_balance + commission_total
        )
        _create_ledger_entry(
            db,
            account,
            kind="platform_commission_earned",
            direction="credit",
            title=f"Platform commission earned on {reference_label}",
            description="ODOS commission recognized from the verified booking payment.",
            amount=commission_total,
            payment_transaction_id=payment_transaction.id,
            metadata={
                "payment_reference": payment_transaction.reference,
                "booking_number": booking.booking_number,
                "commission_rate": booking.commission_rate,
            },
        )

    return account


def book_refund_reversal(
    db: Session,
    account: PlatformTreasuryAccount,
    *,
    label: str,
    reason: str,
    refund_amount: float,
    vendor_liability: float = 0.0,
    delivery_fee: float = 0.0,
    commission: float = 0.0,
    refs: dict | None = None,
    metadata: dict | None = None,
) -> None:
    """The treasury side of any refund, written one way (D26).

    Order cancellations (wallet or manual transfer), returns and booking
    refunds all come here, so a refund always books:
    - cash out;
    - release of the vendor liability for the refunded share;
    - release of the delivery-fee reserve;
    - release of the commission.
    Order refunds to the wallet used to book nothing at all (BIZ-045).
    `refs` carries the keys the entries hang off (order_id plus one of
    order_refund_id, return_request_id or payment_transaction_id). Each of
    those is unique per kind, so a replay can't book twice.
    """
    refs = dict(refs or {})
    refund_amount = round_money(refund_amount)
    vendor_liability = round_money(vendor_liability)
    delivery_fee = round_money(delivery_fee)
    commission = round_money(commission)

    if refund_amount > 0:
        account.current_balance = round_money(account.current_balance - refund_amount)
        account.refunded_total = round_money(account.refunded_total + refund_amount)
        _create_ledger_entry(
            db, account, kind="refund_cash_out", direction="debit",
            title=f"Refund paid for {label}", description=reason,
            amount=refund_amount, metadata=metadata, **refs,
        )
    if vendor_liability > 0:
        account.vendor_liability_balance = round_money(account.vendor_liability_balance - vendor_liability)
        _create_ledger_entry(
            db, account, kind="vendor_liability_reversed", direction="debit",
            title=f"Vendor liability released for {label}",
            description="The vendor's held share was returned with the refund.",
            amount=vendor_liability, metadata=metadata, **refs,
        )
    if delivery_fee > 0:
        account.vendor_liability_balance = round_money(account.vendor_liability_balance - delivery_fee)
        _create_ledger_entry(
            db, account, kind="vendor_delivery_fee_reversed", direction="debit",
            title=f"Delivery fee reserve released for {label}",
            description="The delivery fee held for the vendor was refunded.",
            amount=delivery_fee, metadata=metadata, **refs,
        )
    if commission > 0:
        account.commission_balance = round_money(account.commission_balance - commission)
        _create_ledger_entry(
            db, account, kind="platform_commission_reversed", direction="debit",
            title=f"Commission reversed for {label}",
            description="No commission on what was refunded.",
            amount=commission, metadata=metadata, **refs,
        )


def record_order_refund_adjustments(db: Session, refund, *, backfill: bool = False) -> PlatformTreasuryAccount | None:
    """Book the treasury reversal for a paid order refund (D26, BIZ-045).

    Called when an OrderRefund is paid, to the wallet or by manual transfer.
    The vendors in scope (the refund's vendor, or every vendor on the order)
    are not going to be paid for what was refunded. So their reserved net,
    their commission and, when the delivery fee was refunded, their
    delivery-fee reserve are released.
    Capped by what the order still has reserved after earlier reversals, so a
    refund after a return can't release more than was ever held.
    Idempotent per refund via the (order_refund_id, kind) unique index.
    """
    from app.models import Order
    from app.services.finance_math import voucher_store_id_for

    if refund is None or refund.status != "successful":
        return None
    if db.scalar(select(PlatformLedgerEntry.id).where(
        PlatformLedgerEntry.order_refund_id == refund.id,
        PlatformLedgerEntry.kind == "refund_cash_out",
    )):
        return None
    order = db.get(Order, refund.order_id)
    if order is None:
        return None

    account = get_or_create_platform_treasury_account(db, currency=refund.currency or "GHS")
    allocations = vendor_allocation_map(order, voucher_store_id=voucher_store_id_for(db, order))
    in_scope = (lambda vendor_id: vendor_id == refund.vendor_user_id) if refund.vendor_user_id else (lambda _v: True)
    liability = sum(a["net_amount"] for v, a in allocations.items() if in_scope(v))
    commission = sum(a["commission_amount"] for v, a in allocations.items() if in_scope(v))
    delivery = 0.0
    if float(refund.delivery_amount or 0) > 0:
        delivery = min(
            float(refund.delivery_amount or 0),
            sum(float(p.delivery_fee or 0) for p in (order.packages or [])
                if p.vendor_user_id and in_scope(p.vendor_user_id)),
        )

    # What the order still holds, after any earlier reversals.
    def booked(*kinds):
        return float(db.scalar(select(func.coalesce(func.sum(PlatformLedgerEntry.amount), 0)).where(
            PlatformLedgerEntry.order_id == order.id, PlatformLedgerEntry.kind.in_(kinds))) or 0)

    held_liability = booked("vendor_liability_reserved", "vendor_delivery_fee_reserved") - booked(
        "vendor_liability_reversed", "vendor_delivery_fee_reversed")
    held_commission = booked("platform_commission_earned") - booked("platform_commission_reversed")
    liability = max(0.0, min(liability, held_liability))
    delivery = max(0.0, min(delivery, held_liability - liability))
    commission = max(0.0, min(commission, held_commission))

    metadata = {"order_number": order.order_number, "refund_reference": refund.reference}
    if backfill:
        metadata["backfill"] = "BIZ-045"
    book_refund_reversal(
        db, account,
        label=f"order #{order.order_number} ({refund.reference})",
        reason="Order refund paid to the customer.",
        refund_amount=float(refund.amount or 0),
        vendor_liability=liability, delivery_fee=delivery, commission=commission,
        refs={"order_id": order.id, "order_refund_id": refund.id},
        metadata=metadata,
    )
    return account


def record_refund_adjustments(
    db: Session,
    request: ReturnRequest,
) -> PlatformTreasuryAccount | None:
    if request.status != "refunded":
        return None

    existing_entry = db.scalar(
        select(PlatformLedgerEntry.id).where(
            PlatformLedgerEntry.return_request_id == request.id,
            PlatformLedgerEntry.kind == "refund_cash_out",
        )
    )
    if existing_entry:
        return get_or_create_platform_treasury_account(db)

    order = request.order
    order_item = request.order_item
    if not order or not order_item:
        return None

    account = get_or_create_platform_treasury_account(db)
    # Same voucher scope settlement used, so the reversal equals the credit (BIZ-006).
    from app.services.finance_math import voucher_store_id_for
    from app.services.return_request_service import refunded_share, units_refunded_before

    breakdown = return_reversal_breakdown(
        order,
        order_item,
        request.quantity,
        voucher_store_id=voucher_store_id_for(db, order),
        units_before=units_refunded_before(db, order_item.id, exclude_request_id=request.id),
        share=refunded_share(db, request),
    )
    refund_amount = round_money(request.refund_amount or 0)
    # One writer for every refund's treasury side (D26).
    book_refund_reversal(
        db, account,
        label=f"order #{order.order_number} ({order_item.title} return)",
        reason=f"{order_item.title} refund issued to customer.",
        refund_amount=refund_amount,
        vendor_liability=breakdown["net_amount"],
        commission=breakdown["commission_amount"],
        refs={"order_id": order.id, "return_request_id": request.id},
        metadata={"product_id": order_item.product_id, "quantity": request.quantity},
    )

    total_refunded = round_money(
        sum(
            refunded_request.refund_amount or 0
            for refunded_request in order.return_requests
            if refunded_request.status == "refunded"
        )
    )
    if total_refunded > 0:
        order.payment_status = (
            "refunded"
            if total_refunded >= round_money(order.total_amount)
            else "partially_refunded"
        )
        order.refunded_at = request.resolved_at or request.reviewed_at
        if order.payment_transaction:
            order.payment_transaction.status = order.payment_status
            order.payment_transaction.refunded_at = order.refunded_at

    return account


def record_lost_package_compensation(db: Session, order: Order, *, delivery_id: uuid.UUID, amount: float) -> None:
    """ODOS lost a package it was carrying and now owes the shop for it. The
    shopper's refund already released what was held for this sale, so this is
    new money owed, out of ODOS's own side."""
    account = get_or_create_platform_treasury_account(db)
    account.vendor_liability_balance = round_money(account.vendor_liability_balance + amount)
    _create_ledger_entry(
        db, account, kind="lost_package_compensation", direction="credit",
        title=f"Shop repaid for a lost package on order #{order.order_number}",
        description="An ODOS rider lost the package after collecting it.",
        amount=amount, order_id=order.id, metadata={"delivery_id": str(delivery_id)},
    )


def record_odos_delivery_income(db: Session, order: Order, *, vendor_user_id: uuid.UUID, amount: float) -> None:
    """An ODOS rider made this trip, so what was held for the shop's delivery is
    ODOS's now, along with any part of the trip the shop pays for."""
    if amount <= 0:
        return
    account = get_or_create_platform_treasury_account(db)
    account.vendor_liability_balance = round_money(account.vendor_liability_balance - amount)
    _create_ledger_entry(
        db, account, kind="odos_delivery_income", direction="debit",
        title=f"Delivery on order #{order.order_number} made by an ODOS rider",
        description="No longer owed to the shop: ODOS pays the rider.",
        amount=amount, order_id=order.id, metadata={"vendor_user_id": str(vendor_user_id)},
    )


def record_vendor_payout_paid(
    db: Session,
    withdrawal_request: VendorWithdrawalRequest,
    *,
    payout_channel: str = "paystack",
    already_sent: bool = False,
) -> PlatformTreasuryAccount:
    existing_entry = db.scalar(
        select(PlatformLedgerEntry.id).where(
            PlatformLedgerEntry.vendor_withdrawal_request_id == withdrawal_request.id,
            PlatformLedgerEntry.kind == "vendor_payout_paid",
        )
    )
    if existing_entry:
        return get_or_create_platform_treasury_account(db)

    account = get_or_create_platform_treasury_account(db)
    amount = round_money(withdrawal_request.amount)
    if amount <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The payout amount must be greater than zero.",
        )
    # Money Paystack has already moved is booked whatever the balances say.
    if not already_sent and account.current_balance + 0.01 < amount:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Treasury cash balance is not sufficient for this payout.",
        )
    if not already_sent and account.vendor_liability_balance + 0.01 < amount:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Treasury vendor liability is lower than the requested payout.",
        )

    account.current_balance = round_money(account.current_balance - amount)
    account.vendor_liability_balance = round_money(
        account.vendor_liability_balance - amount
    )
    account.total_payouts_sent = round_money(account.total_payouts_sent + amount)
    _create_ledger_entry(
        db,
        account,
        kind="vendor_payout_paid",
        direction="debit",
        title="Vendor payout marked paid",
        description=f"Payout sent to {withdrawal_request.payout_account_name}.",
        amount=amount,
        vendor_withdrawal_request_id=withdrawal_request.id,
        metadata={
            "vendor_user_id": str(withdrawal_request.vendor_user_id),
            "payout_method_type": withdrawal_request.payout_method_type,
            "payout_provider": withdrawal_request.payout_provider,
            "payout_channel": payout_channel,
        },
    )
    return account


def record_vendor_payout_returned(db: Session, withdrawal_request: VendorWithdrawalRequest) -> None:
    """The bank sent a paid payout back, so ODOS holds the money and owes it again."""
    account = get_or_create_platform_treasury_account(db)
    amount = round_money(withdrawal_request.amount)
    account.current_balance = round_money(account.current_balance + amount)
    account.vendor_liability_balance = round_money(account.vendor_liability_balance + amount)
    account.total_payouts_sent = round_money(account.total_payouts_sent - amount)
    _create_ledger_entry(
        db,
        account,
        kind="vendor_payout_returned",
        direction="credit",
        title="Vendor payout sent back",
        description=f"The transfer to {withdrawal_request.payout_account_name} was reversed.",
        amount=amount,
        vendor_withdrawal_request_id=withdrawal_request.id,
        metadata={"vendor_user_id": str(withdrawal_request.vendor_user_id)},
    )


def record_rider_payout_paid(db: Session, *, request_id: uuid.UUID, name: str, amount: float) -> None:
    """A rider was paid from ODOS's own side: their pay was never held for a shop."""
    account = get_or_create_platform_treasury_account(db)
    account.current_balance = round_money(account.current_balance - amount)
    account.total_payouts_sent = round_money(account.total_payouts_sent + amount)
    _create_ledger_entry(
        db, account, kind="rider_payout_paid", direction="debit",
        title="Rider payout marked paid", description=f"Payout sent to {name}.",
        amount=amount, metadata={"courier_withdrawal_request_id": str(request_id)},
    )


def list_admin_payment_transactions(
    db: Session,
    current_user: User,
    *,
    limit: int = 30,
    offset: int = 0,
) -> AdminPageRead[AdminPaymentTransactionRead]:
    require_admin(current_user)
    statement = (
        select(PaymentTransaction)
        .options(
            selectinload(PaymentTransaction.order),
            selectinload(PaymentTransaction.user),
        )
        .order_by(PaymentTransaction.created_at.desc())
    )
    transactions, has_more = paginate_scalars(db, statement, limit=limit, offset=offset)
    items = [
        AdminPaymentTransactionRead(
            id=transaction.id,
            order_id=transaction.order_id,
            order_number=transaction.order.order_number,
            user_id=transaction.user_id,
            customer_email=transaction.user.email,
            provider=transaction.provider,
            reference=transaction.reference,
            amount=round_money(transaction.order.total_amount),
            currency=transaction.currency,
            status=transaction.status,
            preferred_channel=transaction.preferred_channel,
            processor_fee_amount=amount_from_subunit(transaction.processor_fee_subunit),
            gateway_response=transaction.gateway_response,
            provider_transaction_id=transaction.provider_transaction_id,
            paid_at=transaction.paid_at,
            verified_at=transaction.verified_at,
            created_at=transaction.created_at,
            updated_at=transaction.updated_at,
        )
        for transaction in transactions
        if transaction.order and transaction.user
    ]
    return AdminPageRead(items=items, has_more=has_more)


def list_admin_platform_ledger_entries(
    db: Session,
    current_user: User,
    *,
    limit: int = 30,
    offset: int = 0,
) -> AdminPageRead[AdminPlatformLedgerEntryRead]:
    require_admin(current_user)
    statement = (
        select(PlatformLedgerEntry)
        .options(
            selectinload(PlatformLedgerEntry.order),
            selectinload(PlatformLedgerEntry.payment_transaction),
        )
        .order_by(PlatformLedgerEntry.created_at.desc())
    )
    entries, has_more = paginate_scalars(db, statement, limit=limit, offset=offset)
    return AdminPageRead(
        items=[
            AdminPlatformLedgerEntryRead(
                id=entry.id,
                kind=entry.kind,
                direction=entry.direction,
                title=entry.title,
                description=entry.description,
                amount=round_money(entry.amount),
                current_balance_after=round_money(entry.current_balance_after),
                vendor_liability_balance_after=round_money(
                    entry.vendor_liability_balance_after
                ),
                commission_balance_after=round_money(entry.commission_balance_after),
                order_id=entry.order_id,
                order_number=entry.order.order_number if entry.order else None,
                payment_transaction_id=entry.payment_transaction_id,
                payment_reference=(
                    entry.payment_transaction.reference
                    if entry.payment_transaction
                    else None
                ),
                return_request_id=entry.return_request_id,
                vendor_withdrawal_request_id=entry.vendor_withdrawal_request_id,
                created_at=entry.created_at,
            )
            for entry in entries
        ],
        has_more=has_more,
    )


def get_admin_finance_overview(
    db: Session,
    current_user: User,
) -> AdminFinanceOverviewRead:
    require_admin(current_user)
    account = get_or_create_platform_treasury_account(db)
    pending_withdrawal_total = round_money(
        db.scalar(
            select(func.coalesce(func.sum(VendorWithdrawalRequest.amount), 0)).where(
                VendorWithdrawalRequest.status == "pending"
            )
        )
        or 0
    )
    approved_withdrawal_total = round_money(
        db.scalar(
            select(func.coalesce(func.sum(VendorWithdrawalRequest.amount), 0)).where(
                VendorWithdrawalRequest.status == "approved"
            )
        )
        or 0
    )
    paid_order_count = int(
        db.scalar(select(func.count(Order.id)).where(Order.payment_status.in_(SETTLED_PAYMENT_STATUSES)))
        or 0
    )
    paid_order_volume = round_money(
        db.scalar(
            select(func.coalesce(func.sum(Order.total_amount), 0)).where(
                Order.payment_status.in_(SETTLED_PAYMENT_STATUSES)
            )
        )
        or 0
    )
    return AdminFinanceOverviewRead(
        currency=account.currency,
        current_balance=round_money(account.current_balance),
        vendor_liability_balance=round_money(account.vendor_liability_balance),
        commission_balance=round_money(account.commission_balance),
        gross_collected_total=round_money(account.gross_collected_total),
        processor_fee_total=round_money(account.processor_fee_total),
        refunded_total=round_money(account.refunded_total),
        total_payouts_sent=round_money(account.total_payouts_sent),
        pending_withdrawal_total=pending_withdrawal_total,
        approved_withdrawal_total=approved_withdrawal_total,
        paid_order_count=paid_order_count,
        paid_order_volume=paid_order_volume,
    )
