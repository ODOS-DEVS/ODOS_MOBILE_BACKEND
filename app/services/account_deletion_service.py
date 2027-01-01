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

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.controllers.courier_controller import forget_position
from app.models import (
    ACTIVE_STATUSES,
    Booking,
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
    OrderItem,
    OrderPackage,
    ProviderTeamMember,
    ReturnRequest,
    SavedAddress,
    SavedPaymentMethod,
    Store,
    User,
    UserAuthAccount,
    UserBehaviorEvent,
    UserBlock,
    UserVerifiedPhone,
    VendorApplication,
    VendorRiderInvite,
    VendorWallet,
    VendorWithdrawalRequest,
    WishlistItem,
)
from app.models.assistant import AssistantConversation
from app.models.courier import COURIER_SUSPENDED
from app.models.notification import NotificationEvent
from app.models.resource import ResourceBookmark
from app.models.shopper_alerts import PriceAlert, SavedSearch
from app.models.support_email import INBOUND, SupportEmailThread
from app.models.system_event_log import SystemEventLog
from app.schemas.courier import DOCUMENT_KINDS
from app.services.media_service import remove_private_document
from app.services.profile_photo_service import remove_profile_photo
from app.services.realtime_service import realtime_manager
from app.services.return_request_service import TERMINAL_RETURN_STATUSES
from app.services.service_booking_state import TERMINAL_STATUSES as SETTLED_BOOKING_STATUSES
from app.services.store_lifecycle_service import delete_store, is_deleted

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
                f"Your seller wallet still holds GH₵{owed:,.2f}. "
                "Withdraw it, or contact ODOS support if it is less than you can withdraw."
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

    blockers += _return_and_booking_blockers(db, user)
    return blockers + _rider_blockers(db, user)


def _return_and_booking_blockers(db: Session, user: User) -> list[str]:
    """Either side of a return or a booked job is still waiting on the other."""
    open_returns = select(ReturnRequest.id).where(ReturnRequest.status.notin_(TERMINAL_RETURN_STATUSES)).limit(1)
    open_bookings = select(Booking.id).where(Booking.status.notin_(SETTLED_BOOKING_STATUSES)).limit(1)
    questions = (
        (
            open_returns.where(ReturnRequest.user_id == user.id),
            "You have a return that isn't settled yet. Wait for it to finish first.",
        ),
        (
            open_returns.join(OrderItem, ReturnRequest.order_item_id == OrderItem.id).where(
                OrderItem.vendor_user_id == user.id
            ),
            "A customer's return is waiting on your shop. Settle it first.",
        ),
        (
            open_bookings.where(Booking.customer_user_id == user.id),
            "You have a service booking still open. Finish or cancel it first.",
        ),
        (
            open_bookings.where(Booking.provider_user_id == user.id),
            "A customer has a booking with you. Finish or cancel it first.",
        ),
    )
    return [told for question, told in questions if db.scalar(question)]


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


def _erase_seller(db: Session, user: User) -> list[str]:
    """Closes any shop still open, and takes the person out of the seller records.
    Returns the private documents to destroy once the rest is committed."""
    documents: list[str] = []
    for store in db.scalars(select(Store).where(Store.vendor_user_id == user.id)):
        if not is_deleted(store):
            delete_store(db, store, actor=user)
        if store.business_certificate_key:
            documents.append(store.business_certificate_key)
        store.business_certificate_key = None
        store.phone = store.email = store.whatsapp_url = None
        store.address = store.latitude = store.longitude = None
        db.execute(
            update(ProviderTeamMember)
            .where(ProviderTeamMember.store_id == store.id)
            .values(phone_number=None, email=None)
        )

    wallet = db.scalar(select(VendorWallet).where(VendorWallet.vendor_user_id == user.id))
    if wallet is not None:
        wallet.payout_account_name = wallet.payout_account_number = None
        wallet.payout_provider = wallet.payout_provider_code = None
        wallet.paystack_recipient_code = None

    for application in db.scalars(select(VendorApplication).where(VendorApplication.user_id == user.id)):
        if application.business_certificate_key:
            documents.append(application.business_certificate_key)
        application.business_certificate_key = None
        application.ghana_card_number = application.business_registration_number = None
        application.phone_number = "deleted"
        application.whatsapp_number = None
        application.store_location = application.store_latitude = application.store_longitude = None
    # An approved shop and its application can name the same file.
    return list(dict.fromkeys(documents))


def _erase_support_email(db: Session, user: User, marker: str, proven_email: str | None) -> list[str]:
    """What they wrote to support stays, as their chats do, without who wrote it
    or the files they sent. That includes what they wrote before they had an account,
    but only from an address they proved is theirs."""
    nobody = f"deleted-{marker}@odos.invalid"
    theirs = SupportEmailThread.customer_user_id == user.id
    if proven_email:
        theirs = or_(theirs, SupportEmailThread.customer_email == proven_email.lower())
    threads = db.scalars(select(SupportEmailThread).where(theirs)).all()
    files: list[str] = []
    for thread in threads:
        thread.customer_email, thread.customer_name = nobody, "Deleted user"
        for message in thread.messages:
            if message.direction == INBOUND:
                message.from_email, message.from_name = nobody, "Deleted user"
            message.reply_to, message.copied_to, message.quoted = None, [], ""
            files += [file.storage_key for file in message.attachments if file.storage_key]
            message.attachments = []
    return files


def _erase_addresses(db: Session, user: User) -> None:
    """Orders stay for the shop's books, without who bought or where they live.
    The town stays: it says where a shop sells, not who someone is."""
    theirs = select(Order.id).where(Order.user_id == user.id)
    db.execute(
        update(Order).where(Order.user_id == user.id).values(
            address_full_name="Deleted user", address_phone="", address_street="",
            address_landmark=None, address_house_number=None, address_area=None, address_gps_code=None,
            address_latitude=None, address_longitude=None,
        )
    )
    db.execute(
        update(Delivery).where(Delivery.order_id.in_(theirs))
        .values(dropoff_address=None, dropoff_latitude=None, dropoff_longitude=None)
    )
    db.execute(update(Booking).where(Booking.customer_user_id == user.id).values(location_address=None))
    # What happened stays in the record, without where they were or on what device.
    db.execute(
        update(SystemEventLog).where(SystemEventLog.actor_id == str(user.id)).values(ip_address=None, user_agent=None)
    )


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
    proven_email = user.email if user.is_verified else None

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
    user.forget_phones()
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
        (AssistantConversation, AssistantConversation.user_id),
        (SavedSearch, SavedSearch.user_id),
        (PriceAlert, PriceAlert.user_id),
        (NotificationEvent, NotificationEvent.user_id),
        (ResourceBookmark, ResourceBookmark.user_id),
    ):
        db.execute(delete(model).where(column == user.id))

    # Reports survive on both sides: leaving must not wipe what was reported.
    # What this person wrote to ODOS about it goes.
    db.execute(
        update(ContentReport).where(ContentReport.reporter_user_id == user.id).values(note=None)
    )

    _erase_addresses(db, user)
    documents = _erase_rider(db, user) + _erase_seller(db, user) + _erase_support_email(db, user, marker, proven_email)
    db.commit()
    realtime_manager.close_user_sync(str(user.id))
    remove_profile_photo(db, photo)
    for key in documents:
        remove_private_document(key)
