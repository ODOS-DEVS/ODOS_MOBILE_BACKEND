"""Deleting a user account, without destroying anyone else's records.

Apple requires that an app which creates accounts lets a person delete theirs
from inside the app (Guideline 5.1.1(v)). On a marketplace that is less simple
than it sounds.

A hard delete is not available. User.orders cascades, so removing the row would
take the order history with it -- and those orders are also a vendor's sales
record, the platform's financial record, and the basis for tax reporting. The
data belongs to more parties than the person leaving. What the departing user
is entitled to is that their *personal* data stops being personal, which is
what anonymisation does.

So: refuse while obligations are outstanding, then anonymise the person and
keep the commerce.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.controllers.courier_controller import forget_position
from app.models import (
    ACTIVE_STATUSES,
    CartItem,
    ContentReport,
    Courier,
    CourierApplication,
    CourierStatus,
    CourierWallet,
    CourierWithdrawalRequest,
    CustomerWallet,
    Delivery,
    DeliveryStatus,
    Order,
    OrderPackage,
    SavedAddress,
    SavedPaymentMethod,
    User,
    UserAuthAccount,
    UserBehaviorEvent,
    UserBlock,
    UserVerifiedPhone,
    VendorRiderInvite,
    VendorWallet,
    VendorWithdrawalRequest,
    WishlistItem,
)
from app.models.courier import COURIER_SUSPENDED
from app.schemas.courier import DOCUMENT_KINDS
from app.services.media_service import remove_private_document
from app.services.profile_photo_service import remove_profile_photo
from app.services.realtime_service import realtime_manager

# An order still moving is an obligation between two people. Neither side gets
# to walk away from it by closing an account.
OPEN_ORDER_STATUSES = ("pending", "confirmed", "processing", "ready", "out_for_delivery")

# A withdrawal that has been asked for but not settled is money in flight.
OPEN_WITHDRAWAL_STATUSES = ("pending", "approved", "processing")


def deletion_blockers(db: Session, user: User) -> list[str]:
    """Reasons this account cannot be deleted yet, phrased for the account holder.

    Returned rather than raised so the app can show all of them at once instead
    of revealing them one refusal at a time.
    """
    blockers: list[str] = []

    open_orders = db.scalar(
        select(func.count(Order.id)).where(
            Order.user_id == user.id,
            Order.status.in_(OPEN_ORDER_STATUSES),
        )
    )
    if open_orders:
        blockers.append(
            "You have an order still in progress. It needs to arrive or be cancelled first."
            if open_orders == 1
            else f"You have {open_orders} orders still in progress. "
            "They need to arrive or be cancelled first."
        )

    customer_balance = db.scalar(
        select(CustomerWallet.available_balance).where(CustomerWallet.user_id == user.id)
    )
    if customer_balance and customer_balance > 0:
        blockers.append(
            f"Your wallet still holds GH₵{customer_balance:,.2f}. "
            "Spend it or contact support for a refund first."
        )

    # Vendor obligations. A vendor who still owes fulfilment or is owed money
    # cannot disappear -- customers are waiting on one, and the platform owes
    # the other.
    open_packages = db.scalar(
        select(func.count(OrderPackage.id)).where(
            OrderPackage.vendor_user_id == user.id,
            OrderPackage.vendor_status.in_(OPEN_ORDER_STATUSES),
        )
    )
    if open_packages:
        blockers.append(
            "You have a customer order left to fulfil. Complete or cancel it first."
            if open_packages == 1
            else f"You have {open_packages} customer orders left to fulfil. "
            "Complete or cancel them first."
        )

    vendor_wallet = db.scalar(
        select(VendorWallet).where(VendorWallet.vendor_user_id == user.id)
    )
    if vendor_wallet:
        owed = (vendor_wallet.available_balance or 0) + (
            vendor_wallet.pending_withdrawal_balance or 0
        )
        if owed > 0:
            blockers.append(
                f"Your vendor wallet still holds GH₵{owed:,.2f}. "
                "Withdraw it before deleting your account."
            )

    open_withdrawals = db.scalar(
        select(func.count(VendorWithdrawalRequest.id)).where(
            VendorWithdrawalRequest.vendor_user_id == user.id,
            VendorWithdrawalRequest.status.in_(OPEN_WITHDRAWAL_STATUSES),
        )
    )
    if open_withdrawals:
        blockers.append(
            "You have a withdrawal being processed. Wait for it to complete."
            if open_withdrawals == 1
            else f"You have {open_withdrawals} withdrawals being processed. "
            "Wait for them to complete."
        )

    return blockers + _rider_blockers(db, user)


def _rider_blockers(db: Session, user: User) -> list[str]:
    """A rider holding someone's package, or owed money, can't walk away either."""
    courier = db.scalar(select(Courier).where(Courier.user_id == user.id))
    if courier is None:
        return []
    blockers = []
    # Failed ones too: until the shop confirms it, the package is still with them.
    holding = db.scalar(
        select(Delivery.id)
        .where(
            Delivery.courier_id == courier.id,
            Delivery.status.in_({*ACTIVE_STATUSES, DeliveryStatus.DELIVERY_FAILED.value}),
        )
        .limit(1)
    )
    if holding:
        blockers.append("You still have a delivery. Finish it, or hand it back, first.")
    wallet = db.scalar(select(CourierWallet).where(CourierWallet.courier_id == courier.id))
    if wallet and (wallet.available_balance or 0) > 0:
        blockers.append(
            f"Your rider wallet still holds GH₵{wallet.available_balance:,.2f}. "
            "Withdraw it, or contact ODOS support if it is less than you can withdraw."
        )
    if db.scalar(
        select(CourierWithdrawalRequest.id)
        .where(
            CourierWithdrawalRequest.courier_id == courier.id,
            CourierWithdrawalRequest.status.in_(OPEN_WITHDRAWAL_STATUSES),
        )
        .limit(1)
    ):
        blockers.append("A withdrawal from your rider wallet is still being paid. Wait for it to arrive.")
    return blockers


def _erase_rider(db: Session, user: User) -> list[str]:
    """Everything a rider account says about the person. The deliveries and the
    wallet's ledger stay, attached to nobody. Returns the private documents to
    destroy once the rest is committed."""
    documents: list[str] = []
    application = db.scalar(select(CourierApplication).where(CourierApplication.user_id == user.id))
    if application is not None:
        documents = [
            key for kind in DOCUMENT_KINDS if (key := getattr(application, f"{kind}_document_key", None))
        ]
        db.execute(delete(VendorRiderInvite).where(VendorRiderInvite.phone_number == application.phone_number))
        db.delete(application)
    courier = db.scalar(select(Courier).where(Courier.user_id == user.id))
    if courier is not None:
        courier.is_online = False
        courier.status = COURIER_SUSPENDED
        courier.suspended_reason = "Account deleted"
        courier.plate_number = None
        forget_position(courier)
        wallet = db.scalar(select(CourierWallet).where(CourierWallet.courier_id == courier.id))
        if wallet is not None:
            wallet.payout_account_name = wallet.payout_account_number = None
            wallet.payout_provider = wallet.payout_provider_code = None
            wallet.paystack_recipient_code = None
        db.execute(
            update(CourierWithdrawalRequest)
            .where(CourierWithdrawalRequest.courier_id == courier.id)
            .values(payout_account_name="Deleted user", payout_account_number="deleted")
        )
    user.courier_status = CourierStatus.NONE
    return documents


def delete_account(db: Session, user: User) -> None:
    """Anonymise the account and lock it out. Assumes blockers were checked.

    What goes is anything that only describes the person: their name, contact
    details, addresses, saved cards, cart, wishlist and browsing history.

    What stays is anything that also describes a transaction: orders, payments,
    wallet ledger entries and reviews. Those are deliberately kept and merely
    detached from a real identity -- a vendor's sales history should not develop
    holes because a customer left.
    """
    marker = uuid.uuid4().hex[:12]

    # Email and phone are unique columns, so they must be replaced rather than
    # nulled -- two deleted accounts would otherwise collide. .invalid is
    # reserved by RFC 2606 and can never be a real address.
    user.email = f"deleted-{marker}@odos.invalid"
    user.phone_number = None
    user.full_name = "Deleted user"
    photo, user.avatar_url = user.avatar_url, None
    user.date_of_birth = None
    user.gender = None
    user.city = None
    user.region = None

    # Nothing should be able to sign in as this account again: no password, no
    # linked provider, and every issued token invalidated.
    user.hashed_password = None
    user.expo_push_token = user.push_session_key = None
    user.is_active = False
    user.is_verified = False
    user.phone_verified = False
    user.deleted_at = datetime.now(UTC)
    user.token_version = (user.token_version or 0) + 1

    # Verification and reset material is worthless now and is still personal data.
    user.phone_verification_code_hash = None
    user.phone_verification_phone = None
    user.email_verification_code_hash = None
    user.password_reset_code_hash = None

    for model, column in (
        (CartItem, CartItem.user_id),
        (WishlistItem, WishlistItem.user_id),
        (SavedAddress, SavedAddress.user_id),
        (SavedPaymentMethod, SavedPaymentMethod.user_id),
        (UserBehaviorEvent, UserBehaviorEvent.user_id),
        (UserVerifiedPhone, UserVerifiedPhone.user_id),
        (UserAuthAccount, UserAuthAccount.user_id),
        # Only the blocks they made. Blocks other people made against them stay,
        # or their old reviews would come back to somebody who chose not to see them.
        (UserBlock, UserBlock.blocker_user_id),
    ):
        db.execute(delete(model).where(column == user.id))

    # Reports survive on both sides: leaving must not wipe what was reported.
    # What this person wrote to ODOS about it goes.
    db.execute(
        update(ContentReport).where(ContentReport.reporter_user_id == user.id).values(note=None)
    )

    documents = _erase_rider(db, user)
    db.commit()
    realtime_manager.close_user_sync(str(user.id))
    remove_profile_photo(db, photo)
    for key in documents:
        remove_private_document(key)
