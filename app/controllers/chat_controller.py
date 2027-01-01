import logging
import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload
from starlette.concurrency import run_in_threadpool

from app.controllers.notification_controller import create_notification_event
from app.models import (
    Booking,
    ChatMessage,
    ChatThread,
    ChatThreadType,
    Product,
    Service,
    Store,
    SupportChatStatus,
    User,
    UserRole,
    VendorStatus,
)
from app.schemas.chat import (
    ChatCounterpartRead,
    ChatMessageRead,
    ChatProductSummaryRead,
    ChatServiceSummaryRead,
    ChatStoreSummaryRead,
    ChatThreadEnsurePayload,
    ChatThreadRead,
    SupportChatStatusUpdate,
    SupportChatThreadEnsurePayload,
)
from app.services.admin_rbac import has_permission
from app.services.event_log_service import record_admin_event
from app.services.inventory_service import PLATFORM_STORE_SLUG
from app.services.media_service import save_chat_attachment_upload
from app.services.push_service import (
    build_push_data,
    send_customer_chat_push,
    send_vendor_chat_push,
)
from app.services.realtime_service import realtime_manager
from app.services.safety_service import (
    OPEN,
    BlockState,
    block_state,
    block_states,
    require_can_message,
)
from app.services.support_desk import (
    admin_for_new_thread,
    can_answer,
    colleague_to_assign,
    desk_admins,
    desk_threads,
)

logger = logging.getLogger(__name__)


def require_vendor_access(user: User) -> None:
    if user.role == UserRole.ADMIN:
        return

    if user.vendor_status == VendorStatus.SUSPENDED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Vendor access is currently suspended for this account.",
        )

    if user.vendor_status != VendorStatus.APPROVED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your vendor access is not approved yet.",
        )


def _load_thread(db: Session, thread_id: str | object) -> ChatThread | None:
    return db.scalar(
        select(ChatThread)
        .options(
            selectinload(ChatThread.store),
            selectinload(ChatThread.customer_user),
            selectinload(ChatThread.vendor_user),
            selectinload(ChatThread.assigned_admin_user),
        )
        .where(ChatThread.id == thread_id)
    )


def _serialize_thread(
    thread: ChatThread,
    current_user: User,
    *,
    unread_count: int = 0,
    block: BlockState = OPEN,
) -> ChatThreadRead:
    if thread.thread_type == ChatThreadType.SUPPORT:
        if current_user.id == thread.customer_user_id:
            counterpart = ChatCounterpartRead(
                user_id=thread.vendor_user_id,
                name="ODOS Support",
                avatar_url=thread.vendor_user.avatar_url if thread.vendor_user else thread.store.image_url,
                role="admin",
            )
        else:
            requester_role = "vendor" if "vendor" in thread.customer_user.roles else "customer"
            counterpart = ChatCounterpartRead(
                user_id=thread.customer_user_id,
                name=thread.customer_user.full_name,
                avatar_url=thread.customer_user.avatar_url,
                role=requester_role,
            )
    elif current_user.id == thread.customer_user_id:
        counterpart = ChatCounterpartRead(
            user_id=thread.vendor_user_id,
            name=thread.store.title if thread.store else thread.vendor_user.full_name,
            avatar_url=thread.store.image_url if thread.store else thread.vendor_user.avatar_url,
            role="vendor",
        )
    else:
        counterpart = ChatCounterpartRead(
            user_id=thread.customer_user_id,
            name=thread.customer_user.full_name,
            avatar_url=thread.customer_user.avatar_url,
            role="customer",
        )

    product = None
    if thread.product_id or thread.product_title or thread.product_image_url:
        product = ChatProductSummaryRead(
            id=thread.product_id,
            title=thread.product_title,
            image_url=thread.product_image_url,
        )

    service = None
    if thread.service_id or thread.service_title or thread.service_image_url:
        service = ChatServiceSummaryRead(
            id=thread.service_id,
            title=thread.service_title,
            image_url=thread.service_image_url,
        )

    return ChatThreadRead(
        id=thread.id,
        customer_user_id=thread.customer_user_id,
        vendor_user_id=thread.vendor_user_id,
        thread_type=thread.thread_type.value,
        store=ChatStoreSummaryRead(
            id=thread.store.id,
            title=thread.store.title,
            image_key=thread.store.image_key,
            image_url=thread.store.image_url,
        ),
        counterpart=counterpart,
        subject=thread.subject,
        product=product,
        service=service,
        support_status=thread.support_status.value if thread.support_status else None,
        assigned_admin_user_id=thread.assigned_admin_user_id,
        assigned_admin_name=thread.assigned_admin_user.full_name
        if thread.assigned_admin_user
        else None,
        assigned_admin_at=thread.assigned_admin_at,
        resolved_at=thread.resolved_at,
        last_message_text=thread.last_message_text,
        last_message_at=thread.last_message_at,
        unread_count=unread_count,
        can_message=block.can_message,
        my_block_id=block.my_block_id,
        created_at=thread.created_at,
        updated_at=thread.updated_at,
    )


def _attachment_preview_text(attachment_type: str | None, attachment_name: str | None) -> str:
    if attachment_type == "image":
        return "📷 Photo"
    if attachment_type == "audio":
        return "🎤 Voice message"
    if attachment_type == "file":
        return f"📎 {attachment_name}" if attachment_name else "📎 File"
    return ""


def _serialize_message(message: ChatMessage, thread: ChatThread) -> ChatMessageRead:
    if thread.thread_type == ChatThreadType.SUPPORT:
        # Whoever is not the customer is ODOS. The thread remembers only the last
        # admin to answer, so comparing with that one labelled a colleague's
        # earlier replies as the customer's own.
        if message.sender_user_id != thread.customer_user_id:
            sender_role = "admin"
        else:
            sender_role = "vendor" if "vendor" in thread.customer_user.roles else "customer"
    else:
        sender_role = "customer" if message.sender_user_id == thread.customer_user_id else "vendor"
    return ChatMessageRead(
        id=message.id,
        thread_id=message.thread_id,
        sender_user_id=message.sender_user_id,
        recipient_user_id=message.recipient_user_id,
        sender_role=sender_role,
        body=message.body,
        attachment_url=message.attachment_url,
        attachment_type=message.attachment_type,
        attachment_name=message.attachment_name,
        attachment_duration_seconds=message.attachment_duration_seconds,
        is_read=message.is_read,
        read_at=message.read_at,
        created_at=message.created_at,
    )


def _get_store_or_404(db: Session, store_id: str) -> Store:
    store = db.scalar(select(Store).where(Store.id == store_id))
    if not store:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That shop was not found.",
        )
    return store


def _get_platform_store_or_404(db: Session) -> Store:
    store = db.scalar(select(Store).where(Store.slug == PLATFORM_STORE_SLUG))
    if not store:
        store = Store(
            id=f"store-{uuid.uuid4().hex[:10]}",
            slug=PLATFORM_STORE_SLUG,
            title="ODOS Support",
            category="Support",
            market_id=None,
            market_slug=None,
            image_key="bag",
            image_url=None,
            rating=None,
            address="ODOS Marketplace",
            phone=None,
            email="support@odos.app",
            city="Accra",
            region="Greater Accra",
            distance_km=None,
            travel_minutes=None,
            description="Platform-managed support conversations for ODOS users and vendors.",
            image_banner_key=None,
            image_banner_url=None,
            status="active",
            vendor_user_id=None,
            sort_order=0,
            is_active=True,
        )
        db.add(store)
        db.flush()
    return store


def _get_product_for_store(
    db: Session,
    store: Store,
    product_id: str | None,
) -> Product | None:
    if not product_id:
        return None

    product = db.get(Product, product_id)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That product was not found.",
        )

    if product.store_id != store.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That product isn't sold by this shop.",
        )

    return product


def _get_service_for_store(
    db: Session,
    store: Store,
    service_id: str | None,
) -> Service | None:
    """Resolve the listing an enquiry names, and refuse one that is not theirs.

    Checked against the store for the same reason the product lookup is: the
    id arrives from the client, and a thread that claims to be about another
    provider's listing would show that provider's title and photograph inside
    this conversation.
    """
    if not service_id:
        return None

    service = db.get(Service, service_id)
    if not service:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That service was not found.",
        )

    if service.store_id != store.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That service isn't offered by this shop.",
        )

    return service


def _authorize_thread_participation(
    db: Session,
    thread: ChatThread,
    user: User,
    *,
    admin_permission: str = "support.view",
) -> None:
    """The two people in the conversation, plus support staff who need to be.

    Being an administrator used to be enough on its own. That meant every
    administrator could read every private conversation on the platform --
    measured with an account on the Market Manager role, whose job is
    maintaining market listings and which holds no support permission at all:
    it read a shopper's price negotiation with a vendor and their complaint to
    ODOS, in full, HTTP 200.

    `support.view` exists precisely to decide who may read these, and the
    roles already draw that line; this is what makes the chat controller
    respect it. Reading needs `support.view`, replying `support.respond`, and
    changing a thread's status `support.manage`, so a read-only support role
    cannot answer as ODOS.

    On a support thread the admin's name on it is an assignment, not a right: one
    who has since lost the support role is asked for the permission like anyone.

    Super Admins pass through `has_permission` like any other check.
    """
    is_support = thread.thread_type == ChatThreadType.SUPPORT
    participants = {thread.customer_user_id} if is_support else {thread.customer_user_id, thread.vendor_user_id}
    if user.id in participants:
        return

    if user.role == UserRole.ADMIN and has_permission(db, user, admin_permission):
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="You do not have access to this chat thread.",
    )


def _serialize_read_event(
    *,
    thread_id: uuid.UUID,
    reader_user_id: uuid.UUID,
    message_ids: list[uuid.UUID],
    read_at: datetime,
) -> dict[str, object]:
    return {
        "thread_id": str(thread_id),
        "reader_user_id": str(reader_user_id),
        "message_ids": [str(message_id) for message_id in message_ids],
        "read_at": read_at.isoformat(),
    }


def _other_side(thread: ChatThread, user_id: uuid.UUID) -> uuid.UUID:
    return (
        thread.vendor_user_id if user_id == thread.customer_user_id else thread.customer_user_id
    )


def _thread_block(db: Session, thread: ChatThread, viewer_id: uuid.UUID) -> BlockState:
    # ODOS support always answers, whoever the admin on the other end is.
    if thread.thread_type != ChatThreadType.STORE:
        return OPEN
    return block_state(db, viewer_id, _other_side(thread, viewer_id))


def publish_threads_between(db: Session, one: uuid.UUID, other: uuid.UUID) -> None:
    """Both sides' open chats learn at once that messages were stopped or allowed."""
    for thread in db.scalars(
        select(ChatThread).where(
            ChatThread.thread_type == ChatThreadType.STORE,
            ChatThread.customer_user_id.in_((one, other)),
            ChatThread.vendor_user_id.in_((one, other)),
        )
    ).all():
        _publish_thread_updates(db, thread)


def _publish_thread_updates(db: Session, thread: ChatThread) -> None:
    refreshed_thread = _load_thread(db, thread.id)
    if not refreshed_thread or not refreshed_thread.customer_user or not refreshed_thread.vendor_user:
        return

    customer = refreshed_thread.customer_user
    is_support = refreshed_thread.thread_type == ChatThreadType.SUPPORT
    others = desk_admins(db) if is_support else [refreshed_thread.vendor_user]
    unread = dict(
        db.execute(
            select(ChatMessage.sender_user_id, func.count(ChatMessage.id))
            .where(ChatMessage.thread_id == refreshed_thread.id, ChatMessage.is_read.is_(False))
            .group_by(ChatMessage.sender_user_id)
        ).all()
    )
    from_customer = unread.pop(customer.id, 0)
    to_customer = sum(unread.values())
    for viewer in [customer, *(other for other in others if other.id != customer.id)]:
        realtime_manager.publish_user_event_sync(
            str(viewer.id),
            "chat.thread.updated",
            _serialize_thread(
                refreshed_thread,
                viewer,
                unread_count=to_customer if viewer.id == customer.id else from_customer,
                block=_thread_block(db, refreshed_thread, viewer.id),
            ).model_dump(mode="json"),
        )


def _listeners(db: Session, thread: ChatThread) -> list[str]:
    """Everyone with this conversation on screen: both sides, or the whole desk."""
    if thread.thread_type == ChatThreadType.SUPPORT:
        ids = [thread.customer_user_id, *(admin.id for admin in desk_admins(db))]
    else:
        ids = [thread.customer_user_id, thread.vendor_user_id]
    return [str(user_id) for user_id in dict.fromkeys(ids)]


def _resolve_support_admin(db: Session) -> User:
    admin_user = admin_for_new_thread(db)
    if not admin_user:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Support chat is not available yet.",
        )
    return admin_user


def list_chat_threads(
    db: Session,
    user: User,
    *,
    scope: Literal["customer", "vendor", "support"] = "customer",
) -> list[ChatThreadRead]:
    if scope == "vendor":
        require_vendor_access(user)
        query = select(ChatThread).where(
            ChatThread.vendor_user_id == user.id,
            ChatThread.thread_type == ChatThreadType.STORE,
        )
    elif scope == "support":
        if user.role == UserRole.ADMIN:
            # A shared desk: listing only the threads that name this admin left
            # customers waiting where nobody else on the team could see them.
            if not has_permission(db, user, "support.view"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Your role doesn't include support chats.",
                )
            query = desk_threads()
        else:
            query = select(ChatThread).where(
                ChatThread.customer_user_id == user.id,
                ChatThread.thread_type == ChatThreadType.SUPPORT,
            )
    else:
        query = select(ChatThread).where(
            ChatThread.customer_user_id == user.id,
            ChatThread.thread_type == ChatThreadType.STORE,
        )

    threads = list(
        db.scalars(
            query.options(
                selectinload(ChatThread.store),
                selectinload(ChatThread.customer_user),
                selectinload(ChatThread.vendor_user),
                selectinload(ChatThread.assigned_admin_user),
            ).order_by(ChatThread.last_message_at.desc().nullslast(), ChatThread.updated_at.desc())
        ).all()
    )

    if not threads:
        return []

    unread_counts = {
        thread_id: int(count)
        for thread_id, count in db.execute(
            select(ChatMessage.thread_id, func.count(ChatMessage.id))
            .join(ChatThread, ChatThread.id == ChatMessage.thread_id)
            .where(
                # For the desk, anything the customer sent that nobody has opened,
                # whichever admin it was addressed to at the time.
                ChatMessage.sender_user_id == ChatThread.customer_user_id
                if scope == "support" and user.role == UserRole.ADMIN
                else ChatMessage.recipient_user_id == user.id,
                ChatMessage.is_read.is_(False),
                ChatMessage.thread_id.in_([thread.id for thread in threads]),
            )
            .group_by(ChatMessage.thread_id)
        ).all()
    }

    blocks = (
        block_states(db, user.id, {_other_side(thread, user.id) for thread in threads})
        if scope != "support"
        else {}
    )
    return [
        _serialize_thread(
            thread,
            user,
            unread_count=unread_counts.get(thread.id, 0),
            block=blocks.get(_other_side(thread, user.id), OPEN),
        )
        for thread in threads
    ]


def ensure_store_chat_thread(
    db: Session,
    user: User,
    store_id: str,
    payload: ChatThreadEnsurePayload,
) -> ChatThreadRead:
    store = _get_store_or_404(db, store_id)
    if not store.vendor_user_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This shop can't take messages yet.",
        )

    if store.vendor_user_id == user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This is your own shop, so there is nobody to message.",
        )

    product = _get_product_for_store(db, store, payload.product_id)
    service = _get_service_for_store(db, store, payload.service_id)
    return _open_store_thread(db, store, user.id, user, product=product, service=service)


def ensure_booking_chat_thread(db: Session, user: User, booking_id: uuid.UUID) -> ChatThreadRead:
    """A provider writes to someone who booked them, who may never have written first.

    Only about a booking, so a shop still can't start on people who only looked.
    """
    booking = db.get(Booking, booking_id)
    store = db.get(Store, booking.store_id) if booking else None
    if booking is None or store is None or store.vendor_user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found.")
    require_vendor_access(user)
    if booking.customer_user_id == user.id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="There is nobody to message about this booking."
        )
    service = db.get(Service, booking.service_id)
    return _open_store_thread(db, store, booking.customer_user_id, user, service=service)


def _open_store_thread(
    db: Session,
    store: Store,
    customer_id: uuid.UUID,
    viewer: User,
    *,
    product: Product | None = None,
    service: Service | None = None,
) -> ChatThreadRead:
    other_id = store.vendor_user_id if viewer.id == customer_id else customer_id
    existing = select(ChatThread).where(
        ChatThread.customer_user_id == customer_id,
        ChatThread.store_id == store.id,
        ChatThread.thread_type == ChatThreadType.STORE,
    )
    thread = db.scalar(existing)

    block = block_state(db, viewer.id, other_id)
    if not block.can_message:
        # An old conversation can still be read, and unblocked from; a new one
        # can't be started, and the old one's subject stays as it was.
        if thread is None or thread.vendor_user_id != store.vendor_user_id:
            require_can_message(db, viewer.id, other_id)
        return _serialize_thread(_load_thread(db, thread.id), viewer, block=block)

    if thread is None:
        thread = ChatThread(
            customer_user_id=customer_id,
            vendor_user_id=store.vendor_user_id,
            store_id=store.id,
            thread_type=ChatThreadType.STORE,
        )
        db.add(thread)

    thread.vendor_user_id = store.vendor_user_id

    # One thread per customer per store, so the subject is whatever they most
    # recently asked about. Naming one clears the other: a conversation
    # showing both a toaster and a plumbing job tells the vendor neither.
    # Title and picture come from the listing, never from what was sent, or a
    # shop could be shown a subject somebody made up.
    if product is not None:
        thread.product_id = product.id
        thread.product_title = product.title
        thread.product_image_url = product.image_url
        thread.service_id = thread.service_title = thread.service_image_url = None
    elif service is not None:
        thread.service_id = service.id
        thread.service_title = service.title
        thread.service_image_url = service.image_url
        thread.product_id = thread.product_title = thread.product_image_url = None

    try:
        db.commit()
    except IntegrityError:
        # Opened twice at once: the other one won, and it is the same conversation.
        db.rollback()
        thread = db.scalar(existing)
        if thread is None:
            raise

    created_thread = _load_thread(db, thread.id)
    if not created_thread:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't prepare the chat thread right now.",
        )

    return _serialize_thread(created_thread, viewer, unread_count=0)


def _unread_by(db: Session, thread: ChatThread, user: User) -> int:
    """What `user` has not read: the other side's messages in this conversation."""
    from_customer = ChatMessage.sender_user_id == thread.customer_user_id
    return int(
        db.scalar(
            select(func.count(ChatMessage.id)).where(
                ChatMessage.thread_id == thread.id,
                ChatMessage.is_read.is_(False),
                ~from_customer if user.id == thread.customer_user_id else from_customer,
            )
        )
        or 0
    )


def _reads_for(db: Session, thread: ChatThread, user: User, message: ChatMessage) -> bool:
    """Whether `user` opening this message counts as it being read.

    On a support thread that is anyone who could answer it. Someone who may only
    look must not tell the customer "Seen" and clear it from the desk's unread.
    """
    if thread.thread_type != ChatThreadType.SUPPORT or user.id == thread.customer_user_id:
        return message.recipient_user_id == user.id
    return message.sender_user_id == thread.customer_user_id and can_answer(db, user)


def ensure_support_chat_thread(
    db: Session,
    user: User,
    payload: SupportChatThreadEnsurePayload,
) -> ChatThreadRead:
    if user.role == UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Admin accounts cannot open support chat as requesters.",
        )

    platform_store = _get_platform_store_or_404(db)
    existing = select(ChatThread).where(
        ChatThread.customer_user_id == user.id,
        ChatThread.store_id == platform_store.id,
        ChatThread.thread_type == ChatThreadType.SUPPORT,
    )
    thread = db.scalar(existing)

    if thread is None:
        thread = ChatThread(
            customer_user_id=user.id,
            vendor_user_id=_resolve_support_admin(db).id,
            store_id=platform_store.id,
            thread_type=ChatThreadType.SUPPORT,
            subject=payload.subject,
            support_status=SupportChatStatus.WAITING_ON_ADMIN,
        )
        db.add(thread)
    else:
        # It stays with whoever has it, unless they can no longer answer.
        if not can_answer(db, thread.vendor_user):
            thread.vendor_user_id = _resolve_support_admin(db).id
        if payload.subject and not thread.subject:
            thread.subject = payload.subject
        if thread.support_status is None:
            thread.support_status = SupportChatStatus.WAITING_ON_ADMIN

    try:
        db.commit()
    except IntegrityError:
        # Opened twice at once (two tabs, a double tap): the other one won.
        db.rollback()
        thread = db.scalar(existing)
        if thread is None:
            raise

    created_thread = _load_thread(db, thread.id)
    if not created_thread:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't open support chat right now.",
        )

    return _serialize_thread(created_thread, user, unread_count=_unread_by(db, created_thread, user))


def list_chat_messages(db: Session, user: User, thread_id: str) -> list[ChatMessageRead]:
    thread = _load_thread(db, thread_id)
    if not thread:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That chat thread was not found.",
        )

    _authorize_thread_participation(db, thread, user)

    if user.id == thread.vendor_user_id and thread.thread_type == ChatThreadType.STORE:
        require_vendor_access(user)

    messages = list(
        db.scalars(
            select(ChatMessage)
            .where(ChatMessage.thread_id == thread.id)
            .order_by(ChatMessage.created_at.asc())
        ).all()
    )

    now = datetime.now(UTC)
    did_update_reads = False
    newly_read_message_ids: list[uuid.UUID] = []
    for message in messages:
        if not message.is_read and _reads_for(db, thread, user, message):
            message.is_read = True
            message.read_at = now
            did_update_reads = True
            newly_read_message_ids.append(message.id)

    if did_update_reads:
        db.commit()
        realtime_manager.publish_many_user_event_sync(
            _listeners(db, thread),
            "chat.messages.read",
            _serialize_read_event(
                thread_id=thread.id,
                reader_user_id=user.id,
                message_ids=newly_read_message_ids,
                read_at=now,
            ),
        )
        _publish_thread_updates(db, thread)

    return [_serialize_message(message, thread) for message in messages]


def _chat_route_target_id(thread: ChatThread) -> str:
    return f"{thread.store_id}:{thread.id}"


def _notify_vendor_shopper_message(
    db: Session,
    *,
    thread: ChatThread,
    message: ChatMessage,
    customer: User,
) -> None:
    vendor = thread.vendor_user or db.get(User, thread.vendor_user_id)
    if not vendor or thread.thread_type != ChatThreadType.STORE:
        return

    customer_name = (customer.full_name or "A shopper").strip()
    preview = (message.body or "").strip() or _attachment_preview_text(
        message.attachment_type, message.attachment_name
    )
    if len(preview) > 140:
        preview = f"{preview[:137]}..."

    store_title = thread.store.title if thread.store else "your shop"
    notification_event = create_notification_event(
        db,
        vendor,
        kind="vendor_chat_message",
        title=f"Message from {customer_name}",
        body=preview or "New shopper message waiting for your reply.",
        icon="chatbubble-ellipses-outline",
        accent="info",
        action_label="Reply",
        route_type="vendor_chat",
        route_target_id=_chat_route_target_id(thread),
    )
    send_vendor_chat_push(
        user=vendor,
        title=f"Message from {customer_name}",
        body=preview or "New shopper message waiting for your reply.",
        data=build_push_data(
            push_type="vendor_chat_message",
            route_type="vendor_chat",
            route_target_id=str(thread.id),
            notification_event=notification_event,
            extra={
                "threadId": str(thread.id),
                "storeId": str(thread.store_id),
                "storeName": store_title,
                "customerName": customer_name,
            },
        ),
    )
    db.commit()


def _notify_customer_store_reply(
    db: Session,
    *,
    thread: ChatThread,
    message: ChatMessage,
    vendor: User,
) -> None:
    customer = thread.customer_user or db.get(User, thread.customer_user_id)
    if not customer or thread.thread_type != ChatThreadType.STORE:
        return

    vendor_name = (vendor.full_name or "The shop").strip()
    preview = (message.body or "").strip() or _attachment_preview_text(
        message.attachment_type, message.attachment_name
    )
    if len(preview) > 140:
        preview = f"{preview[:137]}..."

    store_title = thread.store.title if thread.store else "Shop"
    notification_event = create_notification_event(
        db,
        customer,
        kind="customer_chat_message",
        title=f"Reply from {store_title}",
        body=preview or f"{vendor_name} replied to your message.",
        icon="chatbubble-ellipses-outline",
        accent="info",
        action_label="Open chat",
        route_type="customer_chat",
        route_target_id=_chat_route_target_id(thread),
    )
    send_customer_chat_push(
        user=customer,
        title=f"{store_title} replied",
        body=preview or f"{vendor_name} sent you a message.",
        data=build_push_data(
            push_type="customer_chat_message",
            route_type="customer_chat",
            route_target_id=_chat_route_target_id(thread),
            notification_event=notification_event,
            extra={
                "threadId": str(thread.id),
                "storeId": str(thread.store_id),
                "storeName": store_title,
                "vendorName": vendor_name,
            },
        ),
    )
    db.commit()


def _notify_support_reply(db: Session, *, thread: ChatThread, message: ChatMessage) -> None:
    customer = thread.customer_user
    body = message.body.strip() or _attachment_preview_text(message.attachment_type, message.attachment_name)
    if len(body) > 140:
        body = f"{body[:137]}..."
    event = create_notification_event(
        db,
        customer,
        kind="support_chat_message",
        title="ODOS Support replied",
        body=body,
        icon="chatbubble-ellipses-outline",
        accent="info",
        action_label="Open chat",
        route_type="support_chat",
        route_target_id=str(thread.id),
    )
    send_customer_chat_push(
        user=customer,
        title="ODOS Support replied",
        body=body,
        data=build_push_data(
            push_type="support_chat_message",
            route_type="support_chat",
            route_target_id=str(thread.id),
            notification_event=event,
            extra={"threadId": str(thread.id)},
        ),
    )
    db.commit()


async def post_chat_message(
    db: Session,
    user: User,
    thread_id: str,
    *,
    body: str | None,
    attachment: UploadFile | None,
    attachment_duration_seconds: int | None,
) -> ChatMessageRead:
    cleaned_body = (body or "").strip()
    if not cleaned_body and not attachment:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Add a message or an attachment before sending.",
        )

    thread = _load_thread(db, thread_id)
    if not thread:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That chat thread was not found.",
        )

    _authorize_thread_participation(db, thread, user, admin_permission="support.respond")

    if user.id == thread.vendor_user_id and thread.thread_type == ChatThreadType.STORE:
        require_vendor_access(user)

    if thread.thread_type == ChatThreadType.STORE and user.id in {
        thread.customer_user_id,
        thread.vendor_user_id,
    }:
        require_can_message(db, user.id, _other_side(thread, user.id))

    # Only upload once the sender is known to belong to the thread; otherwise
    # anyone could push files into storage by posting to arbitrary thread ids.
    attachment_url: str | None = None
    attachment_type: str | None = None
    attachment_name: str | None = None
    if attachment is not None:
        attachment_url, attachment_type, attachment_name = await save_chat_attachment_upload(
            attachment
        )

    return await run_in_threadpool(
        _save_chat_message, db, user, thread, cleaned_body,
        attachment_url=attachment_url, attachment_type=attachment_type, attachment_name=attachment_name,
        attachment_duration_seconds=attachment_duration_seconds,
    )


def _save_chat_message(
    db: Session,
    user: User,
    thread: ChatThread,
    cleaned_body: str,
    *,
    attachment_url: str | None,
    attachment_type: str | None,
    attachment_name: str | None,
    attachment_duration_seconds: int | None,
) -> ChatMessageRead:
    is_support = thread.thread_type == ChatThreadType.SUPPORT
    from_odos = is_support and user.id != thread.customer_user_id
    if from_odos:
        now = datetime.now(UTC)
        thread.vendor_user_id = user.id
        thread.vendor_user = user
        if thread.assigned_admin_user_id != user.id:
            thread.assigned_admin_user_id = user.id
            thread.assigned_admin_at = now
        # Answering is reading, for the whole desk.
        db.execute(
            update(ChatMessage)
            .where(
                ChatMessage.thread_id == thread.id,
                ChatMessage.sender_user_id == thread.customer_user_id,
                ChatMessage.is_read.is_(False),
            )
            .values(is_read=True, read_at=now)
        )
    elif is_support and not can_answer(db, thread.vendor_user):
        thread.vendor_user = _resolve_support_admin(db)
        thread.vendor_user_id = thread.vendor_user.id

    recipient_user_id = thread.vendor_user_id if user.id == thread.customer_user_id else thread.customer_user_id

    message = ChatMessage(
        thread_id=thread.id,
        sender_user_id=user.id,
        recipient_user_id=recipient_user_id,
        body=cleaned_body,
        attachment_url=attachment_url,
        attachment_type=attachment_type,
        attachment_name=attachment_name,
        attachment_duration_seconds=attachment_duration_seconds if attachment_type == "audio" else None,
    )
    db.add(message)

    now = datetime.now(UTC)
    thread.last_message_text = cleaned_body or _attachment_preview_text(
        attachment_type, attachment_name
    )
    thread.last_message_at = now
    if is_support:
        thread.support_status = (
            SupportChatStatus.WAITING_ON_CUSTOMER if from_odos else SupportChatStatus.WAITING_ON_ADMIN
        )
        thread.resolved_at = None

    db.commit()

    created_message = db.get(ChatMessage, message.id)
    if not created_message:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't save the message right now.",
        )
    serialized_message = _serialize_message(created_message, thread)
    realtime_manager.publish_many_user_event_sync(
        _listeners(db, thread),
        "chat.message.created",
        serialized_message.model_dump(mode="json"),
    )
    _publish_thread_updates(db, thread)

    if (
        thread.thread_type == ChatThreadType.STORE
        and user.id == thread.customer_user_id
        and thread.vendor_user_id
    ):
        customer = thread.customer_user or db.get(User, thread.customer_user_id)
        if customer:
            try:
                _notify_vendor_shopper_message(
                    db,
                    thread=thread,
                    message=created_message,
                    customer=customer,
                )
            except Exception:
                db.rollback()

    if (
        thread.thread_type == ChatThreadType.STORE
        and user.id == thread.vendor_user_id
        and thread.customer_user_id
    ):
        vendor = thread.vendor_user or db.get(User, thread.vendor_user_id)
        if vendor:
            try:
                _notify_customer_store_reply(
                    db,
                    thread=thread,
                    message=created_message,
                    vendor=vendor,
                )
            except Exception:
                db.rollback()

    if from_odos:
        try:
            _notify_support_reply(db, thread=thread, message=created_message)
        except Exception:
            logger.exception("Could not tell the customer ODOS replied")
            db.rollback()

    return serialized_message


def delete_chat_message(db: Session, user: User, message_id: str) -> None:
    message = db.get(ChatMessage, message_id)
    if not message:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That message was not found.",
        )

    thread = _load_thread(db, message.thread_id)
    if not thread:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That chat thread was not found.",
        )

    _authorize_thread_participation(db, thread, user, admin_permission="support.view")

    if message.sender_user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only delete your own messages.",
        )

    remove_chat_message(db, message)


def remove_chat_message(db: Session, message: ChatMessage) -> None:
    """Take a message out of its chat for both sides. The caller has checked who may."""
    message_id = message.id
    thread = _load_thread(db, message.thread_id)
    if not thread:
        return
    thread_id = thread.id
    db.delete(message)
    db.commit()

    realtime_manager.publish_many_user_event_sync(
        _listeners(db, thread),
        "chat.message.deleted",
        {"thread_id": str(thread_id), "message_id": str(message_id)},
    )

    # The deleted message may have been the thread's last-message preview — recompute it.
    latest_message = db.scalar(
        select(ChatMessage)
        .where(ChatMessage.thread_id == thread_id)
        .order_by(ChatMessage.created_at.desc())
        .limit(1)
    )
    thread.last_message_text = (
        (latest_message.body or _attachment_preview_text(
            latest_message.attachment_type, latest_message.attachment_name
        ))
        if latest_message
        else None
    )
    thread.last_message_at = latest_message.created_at if latest_message else None
    db.commit()

    refreshed_thread = _load_thread(db, thread_id)
    if refreshed_thread:
        _publish_thread_updates(db, refreshed_thread)


def update_support_thread_status(
    db: Session,
    user: User,
    thread_id: str,
    payload: SupportChatStatusUpdate,
) -> ChatThreadRead:
    thread = _load_thread(db, thread_id)
    if not thread or thread.thread_type != ChatThreadType.SUPPORT:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That support thread was not found.",
        )

    _authorize_thread_participation(db, thread, user, admin_permission="support.manage")

    if user.role != UserRole.ADMIN:
        if thread.customer_user_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins or the customer can update support thread status.",
            )
        next_status = SupportChatStatus(payload.status)
        if next_status != SupportChatStatus.RESOLVED:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Customers can only mark a support thread as resolved.",
            )
        thread.support_status = next_status
        thread.resolved_at = datetime.now(UTC)
        db.commit()
        refreshed_thread = _load_thread(db, thread.id)
        if not refreshed_thread or not refreshed_thread.vendor_user:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="We couldn't update the support thread right now.",
            )
        _publish_thread_updates(db, refreshed_thread)
        return _serialize_thread(refreshed_thread, user, unread_count=_unread_by(db, refreshed_thread, user))

    next_status = SupportChatStatus(payload.status)
    thread.support_status = next_status
    if thread.assigned_admin_user_id != user.id:
        thread.assigned_admin_user_id = user.id
        thread.assigned_admin_at = datetime.now(UTC)
    thread.resolved_at = datetime.now(UTC) if next_status == SupportChatStatus.RESOLVED else None
    db.commit()

    refreshed_thread = _load_thread(db, thread.id)
    if not refreshed_thread or not refreshed_thread.vendor_user:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="We couldn't update the support thread right now.",
        )

    _publish_thread_updates(db, refreshed_thread)
    return _serialize_thread(refreshed_thread, user, unread_count=_unread_by(db, refreshed_thread, user))


def assign_support_thread(db: Session, user: User, thread_id: str, admin_user_id: uuid.UUID) -> ChatThreadRead:
    thread = _load_thread(db, thread_id)
    if not thread or thread.thread_type != ChatThreadType.SUPPORT:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That support thread was not found.",
        )
    _authorize_thread_participation(db, thread, user, admin_permission="support.respond")
    colleague = colleague_to_assign(db, user, admin_user_id)
    thread.vendor_user = thread.assigned_admin_user = colleague
    thread.assigned_admin_at = datetime.now(UTC)
    record_admin_event(
        db, admin_user=user, event_type="support", action="support.assign", entity_type="support_thread",
        entity_id=str(thread.id), metadata={"assigned_to": str(colleague.id)}, commit=False,
    )
    db.commit()
    refreshed_thread = _load_thread(db, thread.id)
    _publish_thread_updates(db, refreshed_thread)
    return _serialize_thread(refreshed_thread, user, unread_count=_unread_by(db, refreshed_thread, user))
