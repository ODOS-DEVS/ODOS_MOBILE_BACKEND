from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select, union
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, selectinload

from app.controllers.finance_controller import (
    record_lost_package_compensation,
    record_odos_delivery_income,
    record_vendor_payout_paid,
    record_vendor_payout_returned,
)
from app.controllers.notification_controller import (
    create_notification_event,
    order_notification_image,
)
from app.core.admin_pagination import paginate_scalars
from app.core.admin_permissions import list_admins_with_feature
from app.core.config import settings
from app.core.phone import normalize_ghana_mobile
from app.helpers.admin_audit import log_admin_withdrawal_decision
from app.models import (
    Order,
    ReturnRequest,
    Store,
    User,
    UserRole,
    VendorWallet,
    VendorWalletTransaction,
    VendorWithdrawalRequest,
)
from app.schemas.admin import (
    AdminVendorWithdrawalRequestRead,
    AdminVendorWithdrawalUpdate,
)
from app.schemas.pagination import AdminPageRead
from app.schemas.vendor import (
    VendorPayoutInstitutionRead,
    VendorWalletPayoutDetailsUpdate,
    VendorWalletRead,
    VendorWalletReleaseRead,
    VendorWalletTransactionRead,
    VendorWithdrawalCreate,
    VendorWithdrawalRequestRead,
)
from app.services import wallet_idempotency
from app.services.email_service import send_admin_withdrawal_request_email
from app.services.finance_math import return_reversal_breakdown, vendor_allocation_map
from app.services.finance_math import round_money as _round_money
from app.services.money_text import cedis
from app.services.payout_sender import current_payer, may_pay, require_payer, tell_payer
from app.services.paystack_service import (
    TransferOutcomeUnknown,
    create_transfer_recipient,
    initiate_transfer,
    list_transfer_institutions,
    resolve_account_number,
)
from app.services.push_service import vendor_wants_payout_notify
from app.services.realtime_service import realtime_manager
from app.services.sms_service import notify_admins_by_sms

logger = logging.getLogger(__name__)

SUPPORTED_PAYOUT_METHOD_TYPES = {"mobile_money", "bank_transfer"}
SUPPORTED_WITHDRAWAL_STATUSES = {
    "pending",
    "approved",
    "processing",
    "rejected",
    "paid",
    "failed",
}
PAYOUT_METHOD_TO_RECIPIENT_TYPE = {
    "mobile_money": "mobile_money",
    "bank_transfer": "ghipss",
}


def _require_approved_vendor(current_user: User) -> None:
    # Lazy import avoids a circular import: vendor_controller imports helpers
    # from this module at module load time.
    from app.controllers.vendor_controller import require_vendor_access

    require_vendor_access(current_user)


def _mask_account_number(value: str | None) -> str | None:
    if not value:
        return None
    compact = value.strip()
    if len(compact) <= 4:
        return compact
    return f"{'*' * max(len(compact) - 4, 0)}{compact[-4:]}"


def _normalize_provider_identifier(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"[^a-z0-9]+", "", value.strip().lower())


def _fetch_supported_payout_institutions(
    payout_method_type: str,
) -> list[VendorPayoutInstitutionRead]:
    institutions = list_transfer_institutions(
        payout_method_type=payout_method_type,
        currency=settings.paystack_currency,
    )
    result: list[VendorPayoutInstitutionRead] = []
    for entry in institutions:
        code = str(entry.get("code") or "").strip()
        name = str(entry.get("name") or "").strip()
        if not code or not name:
            continue
        result.append(
            VendorPayoutInstitutionRead(
                code=code,
                name=name,
                payout_method_type=payout_method_type,
                currency=str(
                    entry.get("currency") or settings.paystack_currency
                ).upper(),
            )
        )
    return result


def _resolve_payout_institution(
    payout_method_type: str,
    provider_input: str,
) -> VendorPayoutInstitutionRead:
    institutions = _fetch_supported_payout_institutions(payout_method_type)
    normalized_input = _normalize_provider_identifier(provider_input)
    for institution in institutions:
        code_match = _normalize_provider_identifier(institution.code)
        name_match = _normalize_provider_identifier(institution.name)
        if normalized_input in {code_match, name_match}:
            return institution

    readable_type = (
        "mobile money network" if payout_method_type == "mobile_money" else "bank"
    )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=(
            f"Choose a supported {readable_type} from the Paystack payout list "
            "before saving payout details."
        ),
    )


def publish_vendor_wallet_updates(vendor_user_id: uuid.UUID) -> None:
    payload = {
        "vendor_user_id": str(vendor_user_id),
        "occurred_at": datetime.now(UTC).isoformat(),
    }
    realtime_manager.publish_user_event_sync(
        str(vendor_user_id),
        "vendor.wallet.updated",
        payload,
    )
    realtime_manager.publish_user_event_sync(
        str(vendor_user_id),
        "vendor.dashboard.updated",
        payload,
    )


def _serialize_wallet_transaction(
    transaction: VendorWalletTransaction,
) -> VendorWalletTransactionRead:
    return VendorWalletTransactionRead(
        id=transaction.id,
        kind=transaction.kind,
        title=transaction.title,
        amount=_round_money(transaction.amount),
        gross_amount=(
            _round_money(transaction.gross_amount)
            if transaction.gross_amount is not None
            else None
        ),
        commission_amount=(
            _round_money(transaction.commission_amount)
            if transaction.commission_amount is not None
            else None
        ),
        balance_after=_round_money(transaction.balance_after),
        order_id=transaction.order_id,
        return_request_id=transaction.return_request_id,
        withdrawal_request_id=transaction.withdrawal_request_id,
        created_at=transaction.created_at,
    )


def _serialize_vendor_withdrawal_request(
    request: VendorWithdrawalRequest,
) -> VendorWithdrawalRequestRead:
    return VendorWithdrawalRequestRead(
        id=request.id,
        status=request.status,
        amount=_round_money(request.amount),
        note=request.note,
        admin_note=request.admin_note,
        payout_method_type=request.payout_method_type,
        payout_account_name=request.payout_account_name,
        payout_account_number_masked=_mask_account_number(request.payout_account_number)
        or "",
        payout_provider=request.payout_provider,
        transfer_failure_reason=request.transfer_failure_reason,
        reviewed_by_user_id=request.reviewed_by_user_id,
        reviewed_by_name=(
            request.reviewed_by_user.full_name if request.reviewed_by_user else None
        ),
        reviewed_at=request.reviewed_at,
        paid_at=request.paid_at,
        transfer_initiated_at=request.transfer_initiated_at,
        created_at=request.created_at,
        updated_at=request.updated_at,
    )


#: How much history the vendor wallet response carries. The client reveals it
#: a page at a time; this is the ceiling on what it can reveal.
VENDOR_WALLET_HISTORY_LIMIT = 60


def _recent_vendor_transactions(db: Session, wallet: VendorWallet):
    """Newest transactions, ordered and limited in SQL rather than in Python.

    `wallet.transactions` is the entire relationship: reading it to show a
    dozen rows means loading every settlement, refund and payout a vendor has
    ever had. Harmless on a new store and progressively less so on a busy one.
    """
    return list(
        db.scalars(
            select(VendorWalletTransaction)
            .where(VendorWalletTransaction.wallet_id == wallet.id)
            .order_by(VendorWalletTransaction.created_at.desc())
            .limit(VENDOR_WALLET_HISTORY_LIMIT)
        ).all()
    )


#: Statuses a return request leaves behind once it is settled one way or the
#: other. Mirrors return_request_service.TERMINAL_RETURN_STATUSES (imported
#: lazily there would be circular: that module imports this one).
_SETTLED_RETURN_STATUSES = ("rejected", "refunded", "exchanged")


# Orders that will not get a (new) delivered_at: closed ones, and delivered
# ones from before the column was kept. Their window is measured from the
# settlement alone.
_NO_DELIVERY_DATE_COMING = ("cancelled", "expired", "payment_failed", "delivered", "completed")


def _held_orders(vendor_user_id, cutoff: datetime):
    """The orders whose earnings may not be withdrawn yet."""
    from sqlalchemy import or_

    from app.models import Order, ReturnRequest

    recently_settled = select(VendorWalletTransaction.order_id).where(
        VendorWalletTransaction.vendor_user_id == vendor_user_id,
        VendorWalletTransaction.kind == "sale_settlement",
        VendorWalletTransaction.order_id.is_not(None),
        VendorWalletTransaction.created_at > cutoff,
    )
    # D14: the shopper's return window runs from the order's *last* delivery,
    # so the hold must too. Counting from each package's own settlement let a
    # vendor whose package arrived first withdraw while the order was still
    # returnable, then go negative when the return came in (BIZ-007 bypass).
    # An order still waiting on another package has no delivered_at yet and
    # stays held.
    settled_orders = select(VendorWalletTransaction.order_id).where(
        VendorWalletTransaction.vendor_user_id == vendor_user_id,
        VendorWalletTransaction.kind == "sale_settlement",
        VendorWalletTransaction.order_id.is_not(None),
    )
    window_open = select(Order.id).where(
        Order.id.in_(settled_orders),
        or_(
            Order.delivered_at > cutoff,
            Order.delivered_at.is_(None) & Order.status.notin_(_NO_DELIVERY_DATE_COMING),
        ),
    )
    under_return = select(ReturnRequest.order_id).where(
        ReturnRequest.status.notin_(_SETTLED_RETURN_STATUSES),
    )
    return union(recently_settled, window_open, under_return).subquery()


def held_vendor_earnings(db: Session, vendor_user_id, *, now: datetime | None = None) -> float:
    """Earnings still inside the return window, or under an open return (BIZ-007, D4).

    Sales were credited to `available_balance` the moment an order was
    delivered and could be withdrawn the same minute. A shopper who then
    returned the item was refunded with money ODOS had already paid out, and
    the vendor's wallet went negative with no way to recover it.

    Derived from the ledger rather than kept as a second balance: for every
    order whose settlement is younger than `settings.return_window_days`, or
    that has a return still open, the *net* the vendor holds for it (credit
    less any reversal already taken) is held back. Nothing about how earnings
    are credited changes; only what may be withdrawn.
    """
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=int(settings.return_window_days))
    held_orders = _held_orders(vendor_user_id, cutoff)
    per_order = (
        select(func.sum(VendorWalletTransaction.amount).label("net"))
        .where(
            VendorWalletTransaction.vendor_user_id == vendor_user_id,
            VendorWalletTransaction.order_id.in_(select(held_orders.c[0])),
        )
        .group_by(VendorWalletTransaction.order_id)
        .subquery()
    )
    held = db.scalar(select(func.coalesce(func.sum(func.greatest(per_order.c.net, 0)), 0)))
    return _round_money(float(held or 0))


def upcoming_vendor_releases(
    db: Session, vendor_user_id, *, now: datetime | None = None
) -> list[VendorWalletReleaseRead]:
    """The held orders with a day set for their money, soonest first.

    An order under a return, or with a parcel still to come, has no day yet.
    """
    window = timedelta(days=int(settings.return_window_days))
    current = now or datetime.now(UTC)
    held_orders = _held_orders(vendor_user_id, current - window)
    rows = db.execute(
        select(
            Order.id,
            Order.order_number,
            func.sum(VendorWalletTransaction.amount),
            func.greatest(
                func.max(VendorWalletTransaction.created_at).filter(
                    VendorWalletTransaction.kind == "sale_settlement"
                ),
                Order.delivered_at,
            ),
        )
        .join(VendorWalletTransaction, VendorWalletTransaction.order_id == Order.id)
        .where(
            VendorWalletTransaction.vendor_user_id == vendor_user_id,
            Order.id.in_(select(held_orders.c[0])),
            Order.delivered_at.is_not(None) | Order.status.in_(_NO_DELIVERY_DATE_COMING),
            Order.id.not_in(
                select(ReturnRequest.order_id).where(
                    ReturnRequest.status.notin_(_SETTLED_RETURN_STATUSES)
                )
            ),
        )
        .group_by(Order.id)
        .having(func.sum(VendorWalletTransaction.amount) > 0)
    )
    releases = [
        VendorWalletReleaseRead(
            order_id=order_id,
            order_number=order_number,
            amount=_round_money(float(amount)),
            release_at=counted_from + window,
        )
        for order_id, order_number, amount, counted_from in rows
        if counted_from
    ]
    return sorted(releases, key=lambda release: release.release_at)


def withdrawable_balance(db: Session, wallet: VendorWallet) -> float:
    held = held_vendor_earnings(db, wallet.vendor_user_id)
    return _round_money(max(float(wallet.available_balance or 0) - held, 0.0))


def _serialize_vendor_wallet(
    wallet: VendorWallet,
    recent_transactions=None,
) -> VendorWalletRead:
    if recent_transactions is None:
        recent_transactions = sorted(
            wallet.transactions,
            key=lambda transaction: transaction.created_at,
            reverse=True,
        )[:VENDOR_WALLET_HISTORY_LIMIT]
    withdrawal_requests = sorted(
        wallet.withdrawal_requests,
        key=lambda request: request.created_at,
        reverse=True,
    )[:VENDOR_WALLET_HISTORY_LIMIT]
    from sqlalchemy.orm import object_session

    session = object_session(wallet)
    held = held_vendor_earnings(session, wallet.vendor_user_id) if session is not None else 0.0
    # Shown as the part of *this* balance that is held: earlier withdrawals
    # can leave the ledger hold larger than what is left in the wallet.
    held = _round_money(min(held, max(float(wallet.available_balance or 0), 0.0)))
    return VendorWalletRead(
        id=wallet.id,
        vendor_user_id=wallet.vendor_user_id,
        currency=wallet.currency,
        available_balance=_round_money(wallet.available_balance),
        held_balance=held,
        withdrawable_balance=_round_money(max(float(wallet.available_balance or 0) - held, 0.0)),
        earnings_hold_days=int(settings.return_window_days),
        pending_withdrawal_balance=_round_money(wallet.pending_withdrawal_balance),
        lifetime_earnings=_round_money(wallet.lifetime_earnings),
        total_withdrawn=_round_money(wallet.total_withdrawn),
        total_commission=_round_money(wallet.total_commission),
        commission_rate=float(settings.vendor_commission_rate),
        payout_method_type=wallet.payout_method_type,
        payout_account_name=wallet.payout_account_name,
        payout_account_number_masked=_mask_account_number(wallet.payout_account_number),
        payout_provider=wallet.payout_provider,
        recent_transactions=[
            _serialize_wallet_transaction(transaction)
            for transaction in recent_transactions
        ],
        withdrawal_requests=[
            _serialize_vendor_withdrawal_request(request)
            for request in withdrawal_requests
        ],
        upcoming_releases=(
            upcoming_vendor_releases(session, wallet.vendor_user_id)
            if session is not None and held > 0
            else []
        ),
    )


def get_or_create_vendor_wallet(db: Session, vendor_user_id: uuid.UUID) -> VendorWallet:
    find = select(VendorWallet).where(VendorWallet.vendor_user_id == vendor_user_id)
    wallet = db.scalar(find)
    if wallet:
        return wallet
    _insert_vendor_wallet(db, vendor_user_id)
    return db.scalar(find)


def _insert_vendor_wallet(db: Session, vendor_user_id: uuid.UUID) -> None:
    """The first wallet for this vendor, or nothing when another request made it first."""
    db.execute(
        pg_insert(VendorWallet)
        .values(id=uuid.uuid4(), vendor_user_id=vendor_user_id)
        .on_conflict_do_nothing(index_elements=["vendor_user_id"])
    )


def _lock_vendor_wallet(db: Session, vendor_user_id: uuid.UUID) -> VendorWallet:
    """Row-lock the vendor wallet before reading/mutating its balances.

    Must be called inside an open transaction — the lock is held until
    commit/rollback, which serializes concurrent balance changes for this
    vendor (e.g. two withdrawal requests fired back-to-back, or a withdrawal
    request racing a settlement) so `available_balance` can never be read,
    checked, and overwritten from two stale copies at once.
    """
    # Flushed first, because reading the row again would drop unsaved changes.
    db.flush()
    lock = (
        select(VendorWallet)
        .where(VendorWallet.vendor_user_id == vendor_user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    wallet = db.scalar(lock)
    if wallet:
        return wallet
    # Two requests could both see none and both insert; the loser hit the unique
    # index and failed with a 500 (four parallel booking confirmations: 200, 200,
    # 500, 200 -- BIZ-034). Insert-or-nothing, then lock whichever row won.
    _insert_vendor_wallet(db, vendor_user_id)
    return db.scalar(lock)


def _lock_wallet_by_id(db: Session, wallet_id: uuid.UUID) -> VendorWallet:
    db.flush()
    wallet = db.scalar(
        select(VendorWallet)
        .where(VendorWallet.id == wallet_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not wallet:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't load the vendor wallet for this transaction.",
        )
    return wallet


def _load_vendor_wallet(
    db: Session,
    vendor_user_id: uuid.UUID,
) -> VendorWallet:
    wallet = db.scalar(
        select(VendorWallet)
        .options(
            # Transactions are fetched separately and bounded; eager-loading the
            # whole relationship here is what this change exists to stop.
            selectinload(VendorWallet.withdrawal_requests).selectinload(
                VendorWithdrawalRequest.reviewed_by_user
            ),
        )
        .where(VendorWallet.vendor_user_id == vendor_user_id)
    )
    if wallet:
        return wallet

    get_or_create_vendor_wallet(db, vendor_user_id)
    db.commit()
    wallet = db.scalar(
        select(VendorWallet)
        .options(
            # Transactions are fetched separately and bounded; eager-loading the
            # whole relationship here is what this change exists to stop.
            selectinload(VendorWallet.withdrawal_requests).selectinload(
                VendorWithdrawalRequest.reviewed_by_user
            ),
        )
        .where(VendorWallet.vendor_user_id == vendor_user_id)
    )
    if not wallet:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't prepare the vendor wallet.",
        )
    return wallet


def _vendor_allocation_map(
    order: Order,
    *,
    vendor_scope: set[uuid.UUID] | None = None,
    db: Session | None = None,
) -> dict[uuid.UUID, dict[str, float]]:
    voucher_store_id = None
    if db and order.voucher_id:
        from app.models import Voucher

        voucher = db.get(Voucher, order.voucher_id)
        if voucher and voucher.scope == "store" and voucher.store_id:
            voucher_store_id = voucher.store_id
    return vendor_allocation_map(
        order,
        vendor_scope=vendor_scope,
        voucher_store_id=voucher_store_id,
    )


def _delivery_fee_by_vendor(
    order: Order,
    *,
    vendor_scope: set[uuid.UUID] | None = None,
    db: Session | None = None,
) -> dict[uuid.UUID, float]:
    """What each vendor is owed for carrying their own package.

    Reads the fee recorded on the package at checkout rather than re-pricing
    from the store's current settings: a shop that raises its delivery price
    on Tuesday must not be paid the new price for a Monday order the customer
    was charged the old one for.

    A package an ODOS rider carried (delivery.fleet == 'odos') earns the shop
    no delivery fee: the shop paid no rider, ODOS did, and ODOS keeps the fee
    (delivery stage 2). The shop's own riders on the ODOS app are still the
    shop's cost, so a vendor-fleet delivery leaves the fee with the shop.

    Below zero when the shop offered free or cheaper delivery and an ODOS rider
    made the trip: that part was the shop's offer, so the shop pays it.
    """
    from app.services.delivery_settlement_service import odos_carried

    fees: dict[uuid.UUID, float] = {}
    for package in getattr(order, "packages", []) or []:
        vendor_user_id = package.vendor_user_id
        if not vendor_user_id:
            continue
        if vendor_scope and vendor_user_id not in vendor_scope:
            continue
        if db is not None and odos_carried(db, order, package):
            fees[vendor_user_id] = -float(package.shop_delivery_share or 0.0)
            continue
        fees[vendor_user_id] = float(package.delivery_fee or 0.0)
    return fees


def settle_vendor_wallets_for_order(
    db: Session,
    order: Order,
    *,
    vendor_scope: set[uuid.UUID] | None = None,
) -> set[uuid.UUID]:
    """Credit each in-scope vendor for their share of an order.

    `vendor_scope` is how a single package settles on its own. It used to be
    optional in practice as well as in signature -- the delivery lifecycle
    called this with no scope at all, so confirming receipt of one package on
    a three-vendor order paid all three, including the two that had shipped
    nothing. Every caller now passes a scope; the parameter stays optional only
    for the admin paths that genuinely mean "settle the whole order".

    The delivery fee rides along here. It is added to the vendor's net
    **after** commission and is never commissioned itself: the vendor paid a
    rider out of pocket, and taking a cut of a cost reimbursement would just
    recreate, one level down, the problem that moving the fee to the vendor
    was meant to solve.
    """
    allocations = _vendor_allocation_map(order, vendor_scope=vendor_scope, db=db)
    if not allocations:
        return set()

    delivery_fees = _delivery_fee_by_vendor(order, vendor_scope=vendor_scope, db=db)

    changed_vendor_ids: set[uuid.UUID] = set()
    for vendor_user_id, allocation in allocations.items():
        # Lock first, then look (D22). The check used to run before the wallet
        # lock, so two settlements racing on one order could both see "not
        # settled" and both credit; after the lock, a settlement committed by
        # the request we waited on is visible. The unique key backs it up.
        wallet = _lock_vendor_wallet(db, vendor_user_id)
        key = wallet_idempotency.sale_settlement(order.id, vendor_user_id)
        existing_transaction = db.scalar(
            select(VendorWalletTransaction.id).where(
                (VendorWalletTransaction.idempotency_key == key)
                | (
                    (VendorWalletTransaction.vendor_user_id == vendor_user_id)
                    & (VendorWalletTransaction.order_id == order.id)
                    & (VendorWalletTransaction.kind == "sale_settlement")
                )
            )
        )
        if existing_transaction:
            continue

        # A small sale can be worth less than its delivery; it never costs the
        # shop more than it made.
        delivery_fee = max(
            _round_money(delivery_fees.get(vendor_user_id, 0.0)), -_round_money(allocation["net_amount"])
        )
        credited_amount = _round_money(allocation["net_amount"] + delivery_fee)

        wallet.available_balance = _round_money(
            wallet.available_balance + credited_amount
        )
        wallet.lifetime_earnings = _round_money(
            wallet.lifetime_earnings + credited_amount
        )
        wallet.total_commission = _round_money(
            wallet.total_commission + allocation["commission_amount"]
        )

        db.add(
            VendorWalletTransaction(
                wallet_id=wallet.id,
                vendor_user_id=vendor_user_id,
                order_id=order.id,
                kind="sale_settlement",
                idempotency_key=key,
                title=f"Order #{order.order_number} settled",
                amount=credited_amount,
                gross_amount=allocation["gross_amount"],
                commission_amount=allocation["commission_amount"],
                delivery_fee_amount=delivery_fee or None,
                balance_after=wallet.available_balance,
            )
        )

        if delivery_fee <= 0:
            charged = sum(
                float(p.delivery_fee or 0) for p in order.packages if p.vendor_user_id == vendor_user_id
            )
            record_odos_delivery_income(
                db, order, vendor_user_id=vendor_user_id, amount=_round_money(charged - delivery_fee)
            )

        vendor_user = db.get(User, vendor_user_id)
        if vendor_user:
            preview = order_notification_image(order)
            create_notification_event(
                db,
                vendor_user,
                kind="wallet_credit",
                title="Money from a sale is in your wallet",
                body=(
                    (
                        f"Order #{order.order_number} added {wallet.currency} "
                        f"{credited_amount:.2f} to your wallet "
                        f"({wallet.currency} {allocation['net_amount']:.2f} for the items "
                        f"+ {wallet.currency} {delivery_fee:.2f} delivery)."
                    )
                    if delivery_fee > 0
                    else (
                        f"Order #{order.order_number} added {wallet.currency} "
                        f"{credited_amount:.2f} to your wallet "
                        f"({wallet.currency} {allocation['net_amount']:.2f} for the items "
                        f"- {wallet.currency} {-delivery_fee:.2f} for the delivery you offered)."
                    )
                    if delivery_fee < 0
                    else (
                        f"Order #{order.order_number} added {wallet.currency} "
                        f"{credited_amount:.2f} to your wallet."
                    )
                ),
                icon="wallet-outline",
                accent="success",
                action_label="View wallet",
                route_type="vendor_wallet",
                route_target_id=str(wallet.id),
                image_key=preview["image_key"],
                image_url=preview["image_url"],
            )

        changed_vendor_ids.add(vendor_user_id)

    return changed_vendor_ids


def compensate_lost_package(db: Session, order: Order, package, delivery_id: uuid.UUID) -> float:
    """Pay the shop what this sale would have earned it, because ODOS was
    carrying the package when it was lost. Once per delivery. Returns how much."""
    allocation = _vendor_allocation_map(order, vendor_scope={package.vendor_user_id}, db=db).get(
        package.vendor_user_id
    )
    amount = _round_money(allocation["net_amount"]) if allocation else 0.0
    if amount <= 0:
        return 0.0
    wallet = _lock_vendor_wallet(db, package.vendor_user_id)
    key = wallet_idempotency.lost_package(delivery_id)
    if db.scalar(select(VendorWalletTransaction.id).where(VendorWalletTransaction.idempotency_key == key)):
        return 0.0
    wallet.available_balance = _round_money(wallet.available_balance + amount)
    wallet.lifetime_earnings = _round_money(wallet.lifetime_earnings + amount)
    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=package.vendor_user_id,
            order_id=order.id,
            kind="lost_package_compensation",
            idempotency_key=key,
            title=f"Order #{order.order_number} lost by the rider, repaid by ODOS",
            amount=amount,
            gross_amount=allocation["gross_amount"],
            balance_after=wallet.available_balance,
        )
    )
    record_lost_package_compensation(db, order, delivery_id=delivery_id, amount=amount)
    return amount


#: Withdrawal states whose money is still inside ODOS. `processing` is absent on
#: purpose: the Paystack transfer has been initiated and the money may already be
#: in flight, so reducing it would be describing a transfer that has gone.
RECLAIMABLE_WITHDRAWAL_STATUSES = ("pending", "approved")


def _reclaim_from_pending_withdrawals(
    db: Session,
    wallet: VendorWallet,
    amount: float,
) -> float:
    """Take `amount` back from withdrawals reserved but not yet sent. Returns how much.

    A refund used to come out of `available_balance` alone. When the vendor had
    already requested a withdrawal, that money was sitting in
    `pending_withdrawal_balance`, so `available` went negative and the payout stayed
    reserved at its original size -- a vendor could be paid more than they earned.
    `payout_shortfall` now refuses that payout, but refusing it leaves the request
    stuck rather than correct.

    Reserved-but-unsent money is the right place to claw back from: it has not left
    ODOS, and it is the very money the refund is owed from.

    Each request is reduced rather than released wholesale, and a request reduced to
    nothing is rejected -- a zero-amount payout is not a thing to send. Newest first,
    so the request that has waited longest keeps its place in the queue.

    The `+take` ledger row is not decoration. `check_vendor_wallet_balances` holds
    `available_balance` to the sum of the wallet's transactions, and the caller still
    writes the full refund as a debit; without this credit the wallet would stop
    reconciling against its own history.
    """

    remaining = _round_money(amount)
    if remaining <= 0:
        return 0.0

    requests = (
        db.scalars(
            select(VendorWithdrawalRequest)
            .where(
                VendorWithdrawalRequest.wallet_id == wallet.id,
                VendorWithdrawalRequest.status.in_(RECLAIMABLE_WITHDRAWAL_STATUSES),
            )
            .order_by(VendorWithdrawalRequest.created_at.desc())
            .with_for_update()
        )
        .all()
    )

    reclaimed = 0.0
    for request in requests:
        if remaining <= 0:
            break
        reserved = _round_money(request.amount or 0.0)
        if reserved <= 0:
            continue

        take = _round_money(min(reserved, remaining))
        request.amount = _round_money(reserved - take)
        remaining = _round_money(remaining - take)
        reclaimed = _round_money(reclaimed + take)

        wallet.pending_withdrawal_balance = _round_money(
            wallet.pending_withdrawal_balance - take
        )
        wallet.available_balance = _round_money(wallet.available_balance + take)

        emptied = request.amount <= 0
        request.admin_note = (
            f"Reduced by {wallet.currency} {take:.2f} because a refund was settled "
            "against money this withdrawal had reserved."
        )
        if emptied:
            request.status = "rejected"
            request.reviewed_at = datetime.now(UTC)

        title = (
            "Withdrawal cancelled after a refund"
            if emptied
            else "Withdrawal reduced after a refund"
        )

        # `uq_vendor_wallet_tx_vendor_withdrawal_kind` is UNIQUE on
        # (vendor_user_id, withdrawal_request_id, kind), so a second refund against the
        # same withdrawal cannot write a second row -- it would raise IntegrityError and
        # surface as a 500 on a refund that had otherwise worked. Two returns against one
        # large pending withdrawal is an ordinary thing to happen.
        #
        # The existing row is topped up instead. One row per withdrawal per kind is what
        # the constraint asks for, and `check_vendor_wallet_balances` sums amounts, so an
        # accumulated total reconciles exactly as two rows would have.
        #
        # `return_request_id` is deliberately left unset: one refund can reduce several
        # withdrawals, and `uq_vendor_wallet_tx_vendor_return_kind` would then collide on
        # the second of them.
        already_reduced = db.scalar(
            select(VendorWalletTransaction).where(
                VendorWalletTransaction.vendor_user_id == request.vendor_user_id,
                VendorWalletTransaction.withdrawal_request_id == request.id,
                VendorWalletTransaction.kind == "withdrawal_reduced",
            )
        )
        if already_reduced is not None:
            already_reduced.amount = _round_money(already_reduced.amount + take)
            already_reduced.balance_after = wallet.available_balance
            already_reduced.title = title
        else:
            db.add(
                VendorWalletTransaction(
                    wallet_id=wallet.id,
                    vendor_user_id=request.vendor_user_id,
                    withdrawal_request_id=request.id,
                    kind="withdrawal_reduced",
                    title=title,
                    amount=take,
                    balance_after=wallet.available_balance,
                )
            )

        # Said plainly and without jargon: an amount changing on its own is alarming,
        # and a vendor who is not told why reads it as ODOS shorting them.
        if emptied:
            what_changed = (
                f"your {wallet.currency} {take:.2f} withdrawal has been cancelled."
            )
        else:
            what_changed = (
                f"it is now {wallet.currency} {request.amount:.2f} instead of "
                f"{wallet.currency} {reserved:.2f}."
            )

        vendor_user = db.get(User, request.vendor_user_id)
        if vendor_user:
            create_notification_event(
                db,
                vendor_user,
                kind="withdrawal_reduced",
                title=(
                    "Your withdrawal was cancelled"
                    if emptied
                    else "Your withdrawal amount changed"
                ),
                body=(
                    "A refund was settled against money this withdrawal had "
                    f"reserved, so {what_changed} You can request the rest once "
                    "new sales settle."
                ),
                icon="alert-circle-outline",
                accent="warning",
                action_label="View wallet",
                route_type="vendor_wallet",
                route_target_id=str(wallet.id),
            )

    return reclaimed


def reverse_vendor_wallet_for_return_request(
    db: Session,
    request: ReturnRequest,
) -> uuid.UUID | None:
    if request.status != "refunded":
        return None

    order_item = request.order_item
    if not order_item or not order_item.vendor_user_id:
        return None

    existing_sale_settlement = db.scalar(
        select(VendorWalletTransaction.id).where(
            VendorWalletTransaction.vendor_user_id == order_item.vendor_user_id,
            VendorWalletTransaction.order_id == request.order_id,
            VendorWalletTransaction.kind == "sale_settlement",
        )
    )
    if not existing_sale_settlement:
        return None

    # Lock, then look (D22): see settle_vendor_wallets_for_order.
    _lock_vendor_wallet(db, order_item.vendor_user_id)
    reversal_key = wallet_idempotency.refund_reversal(request.id, order_item.vendor_user_id)
    existing_transaction = db.scalar(
        select(VendorWalletTransaction.id).where(
            (VendorWalletTransaction.idempotency_key == reversal_key)
            | (
                (VendorWalletTransaction.vendor_user_id == order_item.vendor_user_id)
                & (VendorWalletTransaction.return_request_id == request.id)
                & (VendorWalletTransaction.kind == "refund_reversal")
            )
        )
    )
    if existing_transaction:
        return None

    order = request.order
    # Same voucher scope settlement used, so the reversal equals the credit (BIZ-006).
    from app.services.finance_math import voucher_store_id_for
    from app.services.return_request_service import refunded_share, units_refunded_before

    reversal = return_reversal_breakdown(
        order,
        order_item,
        request.quantity,
        voucher_store_id=voucher_store_id_for(db, order),
        units_before=units_refunded_before(db, order_item.id, exclude_request_id=request.id),
        share=refunded_share(db, request),
    )
    refund_gross_amount = reversal["gross_amount"]
    refund_commission_amount = reversal["commission_amount"]
    refund_net_amount = reversal["net_amount"]

    wallet = _lock_vendor_wallet(db, order_item.vendor_user_id)
    wallet.available_balance = _round_money(
        wallet.available_balance - refund_net_amount
    )
    wallet.lifetime_earnings = _round_money(
        wallet.lifetime_earnings - refund_net_amount
    )
    wallet.total_commission = _round_money(
        wallet.total_commission - refund_commission_amount
    )

    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=order_item.vendor_user_id,
            order_id=order.id,
            return_request_id=request.id,
            kind="refund_reversal",
            idempotency_key=reversal_key,
            title=f"Refund reversal for order #{order.order_number}",
            amount=-refund_net_amount,
            gross_amount=refund_gross_amount,
            commission_amount=refund_commission_amount,
            balance_after=wallet.available_balance,
        )
    )

    # The debit above is the whole refund, taken from `available` as it always was.
    # If that drove the balance negative, the missing money is sitting in a
    # withdrawal the vendor has requested but which has not been sent -- so take it
    # from there and credit `available` back by what was recovered.
    #
    # Only the overdrawn part is reclaimed. A vendor with the earnings to cover the
    # refund keeps their withdrawal exactly as requested, which is why this reads
    # `available_balance` after the debit rather than reclaiming the refund outright.
    if wallet.available_balance < 0:
        _reclaim_from_pending_withdrawals(db, wallet, -wallet.available_balance)

    vendor_user = db.get(User, order_item.vendor_user_id)
    if vendor_user:
        create_notification_event(
            db,
            vendor_user,
            kind="wallet_reversal",
            title="Refund deducted from your wallet",
            body=(
                f"{wallet.currency} {refund_net_amount:.2f} was reversed for "
                f"{request.order_item.title} after a refund was completed."
            ),
            icon="refresh-circle-outline",
            accent="warning",
            action_label="View wallet",
            route_type="vendor_wallet",
            route_target_id=str(wallet.id),
            image_key=request.order_item.image_key,
            image_url=request.order_item.image_url,
        )

    return order_item.vendor_user_id


def fetch_vendor_wallet(db: Session, current_user: User) -> VendorWalletRead:
    _require_approved_vendor(current_user)
    wallet = _load_vendor_wallet(db, current_user.id)
    return _serialize_vendor_wallet(wallet, _recent_vendor_transactions(db, wallet))


def list_vendor_payout_institutions(
    current_user: User,
    payout_method_type: str,
) -> list[VendorPayoutInstitutionRead]:
    _require_approved_vendor(current_user)
    if payout_method_type not in SUPPORTED_PAYOUT_METHOD_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported payout method.",
        )
    return _fetch_supported_payout_institutions(payout_method_type)


def _payout_account_number(method: str, number: str) -> str:
    """The number as it will be paid to, or a refusal before anything is sent to it."""
    if method == "mobile_money":
        return normalize_ghana_mobile(number)
    digits = re.sub(r"[\s-]", "", number)
    if not re.fullmatch(r"[0-9]{6,20}", digits):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Enter the bank account number, digits only.",
        )
    return digits


def update_vendor_payout_details(
    db: Session,
    current_user: User,
    payload: VendorWalletPayoutDetailsUpdate,
) -> VendorWalletRead:
    _require_approved_vendor(current_user)
    if payload.payout_method_type not in SUPPORTED_PAYOUT_METHOD_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Choose either mobile money or bank transfer for payouts.",
        )

    account_number = _payout_account_number(
        payload.payout_method_type, payload.payout_account_number
    )
    wallet = _load_vendor_wallet(db, current_user.id)
    resolved_provider_name = payload.payout_provider
    resolved_provider_code: str | None = None
    resolved_account_name = payload.payout_account_name
    recipient_code: str | None = None

    if settings.paystack_is_configured:
        institution = _resolve_payout_institution(
            payload.payout_method_type,
            payload.payout_provider,
        )
        resolved_provider_name = institution.name
        resolved_provider_code = institution.code

        if payload.payout_method_type == "bank_transfer":
            resolved_account = resolve_account_number(
                account_number=account_number,
                bank_code=institution.code,
            )
            resolved_account_name = str(
                resolved_account.get("account_name") or payload.payout_account_name
            ).strip()

        recipient = create_transfer_recipient(
            recipient_type=PAYOUT_METHOD_TO_RECIPIENT_TYPE[payload.payout_method_type],
            name=resolved_account_name,
            account_number=account_number,
            bank_code=institution.code,
            currency=settings.paystack_currency,
            description=f"ODOS vendor payout for {current_user.email}",
        )
        recipient_code = str(recipient.get("recipient_code") or "").strip() or None
        if not recipient_code:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Paystack did not return a reusable payout recipient code.",
            )

    wallet.payout_method_type = payload.payout_method_type
    wallet.payout_account_name = resolved_account_name
    wallet.payout_account_number = account_number
    wallet.payout_provider = resolved_provider_name
    wallet.payout_provider_code = resolved_provider_code
    wallet.paystack_recipient_code = recipient_code
    db.commit()
    refreshed_wallet = _load_vendor_wallet(db, current_user.id)
    publish_vendor_wallet_updates(current_user.id)
    return _serialize_vendor_wallet(
        refreshed_wallet, _recent_vendor_transactions(db, refreshed_wallet)
    )


def _dispatch_admin_withdrawal_alert(
    db: Session,
    *,
    vendor: User,
    withdrawal_request: VendorWithdrawalRequest,
    amount: float,
    currency: str,
) -> None:
    admins = list_admins_with_feature(db, "payouts")
    if not admins:
        return

    store = db.scalar(select(Store).where(Store.vendor_user_id == vendor.id))
    store_title = store.title if store else "Unnamed store"
    payout_method = (
        f"{withdrawal_request.payout_method_type or 'Not set'} · "
        f"{withdrawal_request.payout_account_name or 'N/A'}"
    )

    for admin in admins:
        if not admin.email:
            continue
        try:
            send_admin_withdrawal_request_email(
                to_email=admin.email,
                to_name=admin.full_name,
                vendor_name=vendor.full_name or vendor.email,
                store_name=store_title,
                amount_label=f"{currency} {amount:.2f}",
                payout_method=payout_method,
                submitted_at_label=datetime.now(UTC).strftime("%d %b %Y, %I:%M %p UTC"),
                withdrawal_id=str(withdrawal_request.id),
                admin_panel_url=settings.admin_panel_url,
            )
        except Exception:
            logger.exception(
                "Failed to send admin withdrawal alert to %s",
                admin.email,
            )

    notify_admins_by_sms(
        db,
        feature="payouts",
        message=(
            f"ODOS: {vendor.full_name or vendor.email} ({store_title}) requested a "
            f"withdrawal of {currency} {amount:.2f}. Review in the admin panel."
        ),
    )


def create_vendor_withdrawal_request(
    db: Session,
    current_user: User,
    payload: VendorWithdrawalCreate,
) -> VendorWithdrawalRequestRead:
    _require_approved_vendor(current_user)
    # Paying money out to a business nobody has checked is the one step in this
    # file that cannot be undone. Earnings keep accruing either way -- this
    # holds the payout, it does not forfeit it.
    # Imported inside the function: vendor_controller imports this module, so a
    # module-level import here would close the cycle.
    from app.controllers.vendor_controller import get_vendor_store
    from app.services.store_verification_service import (
        require_verified_for_withdrawal,
    )

    require_verified_for_withdrawal(get_vendor_store(db, current_user))
    # Locked (not the eager-loaded read helper) — this function checks the
    # balance and then mutates it, so the row must stay locked across both
    # steps to prevent two concurrent withdrawal requests from both reading
    # the same pre-mutation balance and overdrawing the wallet.
    wallet = _lock_vendor_wallet(db, current_user.id)
    amount = _round_money(payload.amount)

    if amount < float(settings.vendor_withdrawal_minimum):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Withdrawals must be at least "
                f"{cedis(float(settings.vendor_withdrawal_minimum))}."
            ),
        )

    if amount > wallet.available_balance:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You do not have enough available balance for that withdrawal.",
        )
    # Earnings still inside the return window (or under an open return) stay
    # put until it closes, so a refund is never paid from money already gone.
    withdrawable = withdrawable_balance(db, wallet)
    if amount > withdrawable:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"{cedis(withdrawable)} is available to withdraw now. Earnings from recent "
                f"orders are released {int(settings.return_window_days)} days after delivery, "
                "once the return window has closed."
            ),
        )

    if not (
        wallet.payout_method_type
        and wallet.payout_account_name
        and wallet.payout_account_number
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Save your payout method details before requesting a withdrawal.",
        )

    if settings.paystack_is_configured and not wallet.paystack_recipient_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Your payout details are not fully verified yet. Save your payout "
                "details again so ODOS can register them with Paystack."
            ),
        )

    wallet.available_balance = _round_money(wallet.available_balance - amount)
    wallet.pending_withdrawal_balance = _round_money(
        wallet.pending_withdrawal_balance + amount
    )

    withdrawal_request = VendorWithdrawalRequest(
        wallet_id=wallet.id,
        vendor_user_id=current_user.id,
        status="pending",
        amount=amount,
        note=payload.note,
        payout_method_type=wallet.payout_method_type,
        payout_account_name=wallet.payout_account_name,
        payout_account_number=wallet.payout_account_number,
        payout_provider=wallet.payout_provider,
        payout_provider_code=wallet.payout_provider_code,
        paystack_recipient_code=wallet.paystack_recipient_code,
    )
    db.add(withdrawal_request)
    db.flush()

    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=current_user.id,
            withdrawal_request_id=withdrawal_request.id,
            kind="withdrawal_requested",
            title="Withdrawal requested",
            amount=-amount,
            balance_after=wallet.available_balance,
        )
    )

    if vendor_wants_payout_notify(current_user):
        create_notification_event(
            db,
            current_user,
            kind="withdrawal_requested",
            title="We have your withdrawal request",
            body=(
                f"ODOS is checking your {wallet.currency} {amount:.2f} withdrawal before sending it."
            ),
            icon="cash-outline",
            accent="neutral",
            action_label="View wallet",
            route_type="vendor_wallet",
            route_target_id=str(wallet.id),
        )
    db.commit()
    _dispatch_admin_withdrawal_alert(
        db,
        vendor=current_user,
        withdrawal_request=withdrawal_request,
        amount=amount,
        currency=wallet.currency,
    )
    refreshed_wallet = _load_vendor_wallet(db, current_user.id)
    publish_vendor_wallet_updates(current_user.id)
    matching_request = next(
        (
            request
            for request in refreshed_wallet.withdrawal_requests
            if request.id == withdrawal_request.id
        ),
        None,
    )
    if not matching_request:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The withdrawal was created, but we couldn't reload it.",
        )
    return _serialize_vendor_withdrawal_request(matching_request)


def _release_withdrawal_back_to_available_balance(
    db: Session,
    request: VendorWithdrawalRequest,
    *,
    transaction_kind: str,
    transaction_title: str,
) -> None:
    wallet = _lock_wallet_by_id(db, request.wallet_id)
    existing_reversal = db.scalar(
        select(VendorWalletTransaction.id).where(
            VendorWalletTransaction.vendor_user_id == request.vendor_user_id,
            VendorWalletTransaction.withdrawal_request_id == request.id,
            VendorWalletTransaction.kind == transaction_kind,
        )
    )
    if existing_reversal:
        return

    wallet.pending_withdrawal_balance = _round_money(
        wallet.pending_withdrawal_balance - request.amount
    )
    wallet.available_balance = _round_money(wallet.available_balance + request.amount)
    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=request.vendor_user_id,
            withdrawal_request_id=request.id,
            kind=transaction_kind,
            title=transaction_title,
            amount=request.amount,
            balance_after=wallet.available_balance,
        )
    )


def payout_shortfall(wallet, amount: float) -> float:
    """How much of `amount` this wallet has not actually earned. 0.0 when the payout is covered.

    A vendor must never be paid more than they have earned, net of refunds. The wallet's own
    invariant -- `available + pending == lifetime - withdrawn` -- does NOT catch this, because
    a refund taken against reserved funds simply drives `available` negative and the invariant
    still balances. The money is gone and the books still look right.

    The sequence, reproduced end to end:

        vendor withdraws their whole balance   available 493.02 -> 0, pending 493.02
        a refund is settled                    -246.51 from available -> available -246.51,
                                               lifetime 246.51
        admin marks the withdrawal paid        total_withdrawn 493.02

        earned 246.51, paid 493.02, overpaid by 246.51

    The reservation was made before the refund existed, and nothing re-checked it at payout.
    Comparing against `lifetime_earnings` rather than `available_balance` is deliberate:
    available is already net of the reservation, so it cannot answer "has this been earned".
    """
    already_paid = _round_money(wallet.total_withdrawn or 0.0)
    earned = _round_money(wallet.lifetime_earnings or 0.0)
    overshoot = _round_money((already_paid + _round_money(amount)) - earned)
    return overshoot if overshoot > 0 else 0.0


def _require_payout_is_earned(wallet: VendorWallet, amount: float) -> None:
    shortfall = payout_shortfall(wallet, amount)
    if shortfall > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"This payout is {shortfall:.2f} more than the vendor has earned. "
                f"They have earned {_round_money(wallet.lifetime_earnings or 0.0):.2f} and been "
                f"paid {_round_money(wallet.total_withdrawn or 0.0):.2f}. A refund was most "
                "likely settled after this withdrawal was requested. Reject the request and "
                "ask the vendor to raise a new one for the amount now available."
            ),
        )


def _mark_withdrawal_paid(
    db: Session,
    request: VendorWithdrawalRequest,
    *,
    payout_channel: str = "paystack",
    already_sent: bool = False,
) -> None:
    """Record a payout. `already_sent` is for money Paystack has moved: refusing
    to record that would hide a real transfer, so a shortfall is logged instead."""
    wallet = _lock_wallet_by_id(db, request.wallet_id)
    if request.status == "paid":
        return

    # Checked here rather than on the admin route because three paths reach this function --
    # the manual admin transition, the Paystack transfer result, and the non-Paystack branch --
    # and a guard that only covers one of them is not a guard. Inside the wallet lock, before
    # anything moves.
    if already_sent:
        shortfall = payout_shortfall(wallet, request.amount)
        if shortfall > 0:
            logger.error(
                "vendor_payout_exceeds_earnings withdrawal=%s shortfall=%.2f", request.id, shortfall
            )
    else:
        _require_payout_is_earned(wallet, request.amount)

    record_vendor_payout_paid(db, request, payout_channel=payout_channel, already_sent=already_sent)
    wallet.pending_withdrawal_balance = _round_money(
        wallet.pending_withdrawal_balance - request.amount
    )
    wallet.total_withdrawn = _round_money(wallet.total_withdrawn + request.amount)
    request.status = "paid"
    request.paid_at = datetime.now(UTC)
    request.transfer_failure_reason = None


def _initiate_vendor_withdrawal_transfer(
    db: Session,
    request: VendorWithdrawalRequest,
) -> str:
    """Send the money once. Returns Paystack's status for the transfer.

    The reference is saved before the call. If the answer never arrives, the
    request stays `processing` under that reference: Paystack's event can still
    settle it, and nobody can send the same payout again under a new one.
    """
    if not request.paystack_recipient_code:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This withdrawal does not have a verified payout recipient yet. "
                "Ask the vendor to save their payout details again."
            ),
        )

    _require_payout_is_earned(_lock_wallet_by_id(db, request.wallet_id), request.amount)

    status_before = request.status
    reference_before = request.paystack_transfer_reference
    transfer_reference = reference_before or f"wd-{uuid.uuid4().hex}"
    request.paystack_transfer_reference = transfer_reference
    request.status = "processing"
    request.transfer_initiated_at = datetime.now(UTC)
    db.commit()

    try:
        transfer_data = initiate_transfer(
            amount_subunit=int(round(request.amount * 100)),
            recipient_code=request.paystack_recipient_code,
            reference=transfer_reference,
            reason=request.note or f"ODOS vendor payout for withdrawal {request.id}",
            currency=request.wallet.currency,
        )
    except TransferOutcomeUnknown as exc:
        logger.error("vendor_payout_outcome_unknown withdrawal=%s", request.id)
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=(
                "Paystack didn't answer, so this payout may or may not have gone out. It "
                f"stays in processing. Look up {transfer_reference} in Paystack before you "
                "confirm it or mark it failed."
            ),
        ) from exc
    except HTTPException:
        request.status = status_before
        request.paystack_transfer_reference = reference_before
        request.transfer_initiated_at = None
        db.commit()
        raise
    provider_status = str(transfer_data.get("status") or "").strip().lower()
    if provider_status == "otp":
        request.status = status_before
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Paystack transfer OTP is enabled for this business account. "
                "Disable transfer OTP or switch to an approval flow before using "
                "automatic ODOS disbursements."
            ),
        )

    request.paystack_transfer_code = (
        str(transfer_data.get("transfer_code") or "").strip() or None
    )
    request.paystack_transfer_id = (
        str(transfer_data.get("id")) if transfer_data.get("id") is not None else None
    )
    request.transfer_failure_reason = None
    return provider_status or "pending"


def _should_use_paystack_transfer(payload: AdminVendorWithdrawalUpdate) -> bool:
    return (
        settings.paystack_is_live
        and settings.paystack_payouts_enabled
        and not payload.confirm_manual_payout
    )


def _require_money_was_sent(payload: AdminVendorWithdrawalUpdate) -> None:
    """Refuse to record a payout nobody made.

    With Paystack payouts off, "Send via Paystack" used to skip the transfer and
    mark the request paid anyway, so the wallet was debited and the vendor was
    told the money had gone when it had not.
    """
    if payload.confirm_manual_payout:
        if len(payload.payout_reference or "") < 4:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Enter the transaction ID from the payment message, so this payout can be traced.",
            )
        return
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            "Paystack payouts aren't live here, so no money was sent. Pay the "
            "vendor yourself, then use Confirm manual to record it."
        ),
    )


def _raise_paystack_payout_error(exc: HTTPException) -> None:
    detail = str(exc.detail or "").strip()
    lowered = detail.lower()
    if "starter" in lowered:
        raise HTTPException(
            status_code=exc.status_code,
            detail=(
                f"{detail} Paystack Starter businesses cannot send automatic transfers. "
                "Upgrade to a Registered business on Paystack, or confirm the payout "
                "manually after you send the money to the vendor yourself."
            ),
        ) from exc
    raise exc


def _take_back_returned_withdrawal(db: Session, request: VendorWithdrawalRequest) -> None:
    """A payout marked failed, and handed back to the shop, went out after all."""
    wallet = _lock_wallet_by_id(db, request.wallet_id)
    wallet.available_balance = _round_money(wallet.available_balance - request.amount)
    wallet.pending_withdrawal_balance = _round_money(wallet.pending_withdrawal_balance + request.amount)
    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=request.vendor_user_id,
            withdrawal_request_id=request.id,
            kind="withdrawal_sent_after_all",
            title="Withdrawal reached your account after all",
            amount=-request.amount,
            balance_after=wallet.available_balance,
        )
    )
    logger.error("vendor_payout_sent_after_return withdrawal=%s amount=%.2f", request.id, request.amount)


def _return_paid_withdrawal(db: Session, request: VendorWithdrawalRequest) -> None:
    """The bank reversed a payout that had been recorded as paid."""
    wallet = _lock_wallet_by_id(db, request.wallet_id)
    record_vendor_payout_returned(db, request)
    wallet.total_withdrawn = _round_money(wallet.total_withdrawn - request.amount)
    wallet.available_balance = _round_money(wallet.available_balance + request.amount)
    db.add(
        VendorWalletTransaction(
            wallet_id=wallet.id,
            vendor_user_id=request.vendor_user_id,
            withdrawal_request_id=request.id,
            kind="withdrawal_reversed",
            title="Withdrawal sent back by your bank",
            amount=request.amount,
            balance_after=wallet.available_balance,
        )
    )


def reconcile_paystack_transfer_event(
    db: Session,
    *,
    reference: str,
    event_type: str,
    transfer_payload: dict,
) -> uuid.UUID | None:
    request = db.scalar(
        select(VendorWithdrawalRequest)
        .options(
            selectinload(VendorWithdrawalRequest.wallet),
            selectinload(VendorWithdrawalRequest.vendor_user),
            selectinload(VendorWithdrawalRequest.reviewed_by_user),
        )
        .where(VendorWithdrawalRequest.paystack_transfer_reference == reference)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not request:
        return None

    event_status = str(transfer_payload.get("status") or "").strip().lower()
    succeeded = event_type == "transfer.success"
    returned = event_type == "transfer.reversed" or event_status == "reversed"
    if succeeded:
        nothing_new = request.status == "paid" or db.scalar(
            select(VendorWalletTransaction.id).where(
                VendorWalletTransaction.withdrawal_request_id == request.id,
                VendorWalletTransaction.kind == "withdrawal_reversed",
            )
        )
    else:
        # A paid payout can only be undone by a reversal, and one already given
        # back must not be given back again.
        nothing_new = request.status in {"failed", "rejected"} or (request.status == "paid" and not returned)
    if nothing_new:
        return None
    request.paystack_transfer_code = (
        str(transfer_payload.get("transfer_code") or "").strip()
        or request.paystack_transfer_code
    )
    request.paystack_transfer_id = (
        str(transfer_payload.get("id"))
        if transfer_payload.get("id") is not None
        else request.paystack_transfer_id
    )

    if succeeded:
        if request.status in {"failed", "rejected"}:
            _take_back_returned_withdrawal(db, request)
        _mark_withdrawal_paid(db, request, already_sent=True)
        if vendor_wants_payout_notify(request.vendor_user):
            create_notification_event(
                db,
                request.vendor_user,
                kind="withdrawal_updated",
                title="Withdrawal paid out",
                body=(
                    f"Your {request.wallet.currency} {request.amount:.2f} withdrawal "
                    "has been sent successfully."
                ),
                icon="cash-outline",
                accent="success",
                action_label="View wallet",
                route_type="vendor_wallet",
                route_target_id=str(request.wallet.id),
            )
    else:
        was_paid = request.status == "paid"
        request.status = "failed"
        request.paid_at = None
        request.transfer_failure_reason = str(
            transfer_payload.get("reason")
            or transfer_payload.get("failures")
            or "Paystack could not complete this transfer."
        )[:255]
        if was_paid:
            _return_paid_withdrawal(db, request)
        else:
            _release_withdrawal_back_to_available_balance(
                db,
                request,
                transaction_kind="withdrawal_reversed" if returned else "withdrawal_failed",
                transaction_title="Withdrawal returned after transfer failure",
            )
        if vendor_wants_payout_notify(request.vendor_user):
            create_notification_event(
                db,
                request.vendor_user,
                kind="withdrawal_updated",
                title="Withdrawal transfer failed",
                body=(
                    f"ODOS could not complete your {request.wallet.currency} "
                    f"{request.amount:.2f} transfer, so the money has been returned "
                    "to your available wallet balance."
                ),
                icon="alert-circle-outline",
                accent="warning",
                action_label="View wallet",
                route_type="vendor_wallet",
                route_target_id=str(request.wallet.id),
            )

    return request.vendor_user_id


def _serialize_admin_vendor_withdrawal_request(
    db: Session,
    request: VendorWithdrawalRequest,
    *,
    store_name_map: dict[uuid.UUID, str | None],
    admin: User,
) -> AdminVendorWithdrawalRequestRead:
    may_process = _may_see_payout_number(db, admin)
    return AdminVendorWithdrawalRequestRead(
        id=request.id,
        wallet_id=request.wallet_id,
        vendor_user_id=request.vendor_user_id,
        vendor_name=request.vendor_user.full_name,
        vendor_email=request.vendor_user.email,
        store_name=store_name_map.get(request.vendor_user_id),
        currency=request.wallet.currency,
        status=request.status,
        amount=_round_money(request.amount),
        note=request.note,
        admin_note=request.admin_note,
        payout_method_type=request.payout_method_type,
        payout_account_name=request.payout_account_name,
        payout_account_number_masked=_mask_account_number(request.payout_account_number)
        or "",
        payout_account_number=request.payout_account_number if may_process else None,
        payout_provider=request.payout_provider,
        payout_reference=request.payout_reference,
        paid_from_ending=request.paid_from_ending,
        you_pay=may_process and may_pay(current_payer(db)[0], admin, request.vendor_user_id),
        paystack_transfer_reference=request.paystack_transfer_reference,
        paystack_transfer_code=request.paystack_transfer_code,
        transfer_failure_reason=request.transfer_failure_reason,
        transfer_initiated_at=request.transfer_initiated_at,
        wallet_available_balance=_round_money(request.wallet.available_balance),
        wallet_pending_withdrawal_balance=_round_money(
            request.wallet.pending_withdrawal_balance
        ),
        wallet_lifetime_earnings=_round_money(request.wallet.lifetime_earnings or 0.0),
        wallet_total_withdrawn=_round_money(request.wallet.total_withdrawn or 0.0),
        # Only meaningful while the payout can still be made. Once `paid`, the amount
        # is already inside `total_withdrawn`, so asking "would paying this overshoot"
        # counts it twice -- the already-overpaid request in the QA data reported a
        # 739.53 shortfall on a 493.02 payout. Rejected and failed requests will never
        # be paid, so the question does not arise there either.
        payout_shortfall=(
            payout_shortfall(request.wallet, request.amount)
            if request.status in RECLAIMABLE_WITHDRAWAL_STATUSES
            else 0.0
        ),
        reviewed_by_user_id=request.reviewed_by_user_id,
        reviewed_by_name=(
            request.reviewed_by_user.full_name if request.reviewed_by_user else None
        ),
        reviewed_at=request.reviewed_at,
        paid_at=request.paid_at,
        created_at=request.created_at,
        updated_at=request.updated_at,
    )


def list_admin_vendor_withdrawal_requests(
    db: Session,
    current_user: User,
    *,
    limit: int = 30,
    offset: int = 0,
) -> AdminPageRead[AdminVendorWithdrawalRequestRead]:
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access is required for this action.",
        )

    statement = (
        select(VendorWithdrawalRequest)
        .options(
            selectinload(VendorWithdrawalRequest.wallet),
            selectinload(VendorWithdrawalRequest.vendor_user),
            selectinload(VendorWithdrawalRequest.reviewed_by_user),
        )
        .order_by(VendorWithdrawalRequest.created_at.desc())
    )
    requests, has_more = paginate_scalars(db, statement, limit=limit, offset=offset)
    vendor_ids = {request.vendor_user_id for request in requests}
    store_rows = (
        db.execute(
            select(Store.vendor_user_id, Store.title)
            .where(Store.vendor_user_id.in_(vendor_ids))
            .order_by(Store.created_at.asc())
        ).all()
        if vendor_ids
        else []
    )
    store_name_map: dict[uuid.UUID, str | None] = {}
    for vendor_user_id, store_title in store_rows:
        store_name_map.setdefault(vendor_user_id, store_title)

    return AdminPageRead(
        items=[
            _serialize_admin_vendor_withdrawal_request(
                db,
                request,
                store_name_map=store_name_map,
                admin=current_user,
            )
            for request in requests
        ],
        has_more=has_more,
    )


#: Which permission each withdrawal decision needs.
#:
#: Deciding that a vendor is owed money and actually sending it are different
#: jobs -- `payouts.approve` and `payouts.process` exist to keep them apart, and
#: the Finance Manager and Treasury Officer roles are built on that split.
#:
#: The route guard is `require_admin_feature("payouts")`, which only asks
#: whether the caller may reach the payouts area at all. One endpoint serves
#: every transition, so the permission has to be chosen from the status being
#: requested; a static dependency cannot see the body.
#:
#: Measured before this existed: an administrator holding `payouts.approve` and
#: `payouts.view` -- and deliberately NOT `payouts.process` -- marked a
#: withdrawal `paid` and got HTTP 200. The separation existed in the role
#: definitions and nowhere else.
PAYOUT_DECISION_PERMISSIONS: dict[str, str] = {
    "approved": "payouts.approve",
    "rejected": "payouts.approve",
    "pending": "payouts.approve",
    "paid": "payouts.process",
    "processing": "payouts.process",
    "failed": "payouts.process",
}


def _may_see_payout_number(db: Session, user: User) -> bool:
    """Whoever sends the money needs the whole number to send it to."""
    from app.services.admin_rbac import has_permission

    return has_permission(db, user, "payouts.process")


def _require_payout_permission_for(db: Session, user: User, requested_status: str) -> None:
    from app.services.admin_rbac import has_permission

    code = PAYOUT_DECISION_PERMISSIONS.get(requested_status)
    if code is None:
        return
    if not has_permission(db, user, code):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to perform this action.",
        )


def update_admin_vendor_withdrawal_request(
    db: Session,
    current_user: User,
    request_id: str,
    payload: AdminVendorWithdrawalUpdate,
) -> AdminVendorWithdrawalRequestRead:
    if current_user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access is required for this action.",
        )
    if payload.status not in SUPPORTED_WITHDRAWAL_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unsupported withdrawal status.",
        )

    _require_payout_permission_for(db, current_user, payload.status)

    request = db.scalar(
        select(VendorWithdrawalRequest)
        .options(
            selectinload(VendorWithdrawalRequest.wallet),
            selectinload(VendorWithdrawalRequest.vendor_user),
            selectinload(VendorWithdrawalRequest.reviewed_by_user),
        )
        .where(VendorWithdrawalRequest.id == request_id)
        # Two people deciding at once: the second waits, then sees what the first did.
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not request:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Withdrawal request not found.",
        )

    if (
        request.status in {"paid", "rejected", "failed"}
        and payload.status != request.status
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Resolved withdrawal requests cannot be changed again.",
        )
    if request.status == "processing" and not (
        payload.status in {"processing", "failed"}
        or (payload.status == "paid" and payload.confirm_manual_payout)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "This payout is already on its way with Paystack. Check it there, then "
                "confirm it by hand or mark it failed."
            ),
        )

    wallet = request.wallet
    previous_status = request.status
    next_status = payload.status
    newly_approved = next_status == "approved" and previous_status != "approved"
    paid_by_hand = False

    if previous_status not in {"rejected", "failed"} and next_status == "rejected":
        _release_withdrawal_back_to_available_balance(
            db,
            request,
            transaction_kind="withdrawal_rejected",
            transaction_title="Withdrawal request declined",
        )
        request.transfer_failure_reason = None
        request.paid_at = None
    elif previous_status != "paid" and next_status == "paid":
        if _should_use_paystack_transfer(payload):
            try:
                provider_status = _initiate_vendor_withdrawal_transfer(db, request)
            except HTTPException as exc:
                _raise_paystack_payout_error(exc)
            request.status = "processing"
            request.paid_at = None
            request.transfer_failure_reason = None
            next_status = "processing"
            if provider_status == "success":
                _mark_withdrawal_paid(db, request, payout_channel="paystack", already_sent=True)
                next_status = "paid"
        else:
            _require_money_was_sent(payload)
            sent_from = require_payer(db, current_user, request.vendor_user_id)
            _mark_withdrawal_paid(db, request, payout_channel="manual")
            request.payout_reference = payload.payout_reference
            request.paid_from_ending = sent_from
            paid_by_hand = True
    elif next_status == "approved":
        request.paid_at = None
        request.transfer_failure_reason = None
    elif previous_status != "failed" and next_status == "failed":
        _release_withdrawal_back_to_available_balance(
            db,
            request,
            transaction_kind="withdrawal_failed",
            transaction_title="Withdrawal returned after transfer failure",
        )
        request.paid_at = None

    # Read before the overwrite: request.status is mutated in place, so the
    # audit entry would otherwise record the new value as both before and after.
    previous_status = request.status
    request.status = next_status
    request.admin_note = payload.admin_note
    request.reviewed_by_user_id = current_user.id
    request.reviewed_at = datetime.now(UTC)

    log_admin_withdrawal_decision(
        db,
        admin_user=current_user,
        withdrawal_request_id=str(request.id),
        vendor_user_id=str(request.vendor_user_id),
        amount=float(request.amount),
        currency=str(wallet.currency),
        before_status=previous_status,
        after_status=next_status,
        admin_note=payload.admin_note,
        payout_reference=request.payout_reference,
    )
    if newly_approved:
        tell_payer(
            db, current_user, owner_id=request.vendor_user_id, route="admin_payout", target=str(request.id),
            body=f"Send {wallet.currency} {request.amount:.2f} to {request.payout_account_name}, then mark it as paid.",
        )

    if next_status == "paid":
        message_title = "Withdrawal paid out"
        message_body = f"Your {wallet.currency} {request.amount:.2f} withdrawal has been marked paid."
        if paid_by_hand:
            message_body = (
                f"Your {wallet.currency} {request.amount:.2f} withdrawal has been sent "
                f"(transaction ID {request.payout_reference})."
            )
        accent = "success"
    elif next_status == "approved":
        message_title = "Withdrawal approved"
        message_body = f"Your {wallet.currency} {request.amount:.2f} withdrawal is approved and awaiting payout."
        accent = "success"
    elif next_status == "processing":
        message_title = "Withdrawal payout started"
        message_body = f"ODOS has started processing your {wallet.currency} {request.amount:.2f} payout."
        accent = "neutral"
    elif next_status == "failed":
        message_title = "Withdrawal payout failed"
        message_body = f"Your {wallet.currency} {request.amount:.2f} payout could not be completed."
        accent = "warning"
    elif next_status == "rejected":
        message_title = "Withdrawal declined"
        message_body = (
            f"Your {wallet.currency} {request.amount:.2f} withdrawal was declined."
        )
        accent = "warning"
    else:
        message_title = "Withdrawal updated"
        message_body = f"Your {wallet.currency} {request.amount:.2f} withdrawal is now {next_status}."
        accent = "neutral"

    if vendor_wants_payout_notify(request.vendor_user):
        create_notification_event(
            db,
            request.vendor_user,
            kind="withdrawal_updated",
            title=message_title,
            body=message_body,
            icon="cash-outline",
            accent=accent,
            action_label="View wallet",
            route_type="vendor_wallet",
            route_target_id=str(wallet.id),
        )

    db.commit()
    refreshed_request = db.scalar(
        select(VendorWithdrawalRequest)
        .options(
            selectinload(VendorWithdrawalRequest.wallet),
            selectinload(VendorWithdrawalRequest.vendor_user),
            selectinload(VendorWithdrawalRequest.reviewed_by_user),
        )
        .where(VendorWithdrawalRequest.id == request.id)
    )
    if not refreshed_request:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The withdrawal request was updated, but we couldn't reload it.",
        )

    store_title = db.scalar(
        select(Store.title).where(
            Store.vendor_user_id == refreshed_request.vendor_user_id
        )
    )
    publish_vendor_wallet_updates(refreshed_request.vendor_user_id)
    return _serialize_admin_vendor_withdrawal_request(
        db,
        refreshed_request,
        store_name_map={refreshed_request.vendor_user_id: store_title},
        admin=current_user,
    )
