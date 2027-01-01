import uuid
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import NotificationEvent, NotificationRead, Order, User
from app.models.vendor import VendorStatus
from app.schemas.notification import NotificationEventRead, NotificationPageRead
from app.services.delivery_realtime import send_after_commit
from app.services.notification_audience import VENDOR_KINDS

DEFAULT_NOTIFICATION_PAGE_SIZE = 25
MAX_NOTIFICATION_PAGE_SIZE = 50


def normalize_notification_page_params(limit: int | None, offset: int | None) -> tuple[int, int]:
    resolved_limit = DEFAULT_NOTIFICATION_PAGE_SIZE if limit is None else limit
    resolved_offset = 0 if offset is None else offset
    return max(1, min(resolved_limit, MAX_NOTIFICATION_PAGE_SIZE)), max(0, resolved_offset)


def order_notification_image(order: Order) -> dict[str, str | None]:
    if not order.items:
        return {"image_key": None, "image_url": None}

    item = order.items[0]
    return {
        "image_key": item.image_key,
        "image_url": item.image_url,
    }


def create_notification_event(
    db: Session,
    user: User,
    *,
    kind: str,
    title: str,
    body: str,
    icon: str,
    accent: str = "neutral",
    action_label: str | None = None,
    route_type: str | None = None,
    route_target_id: str | None = None,
    image_key: str | None = None,
    image_url: str | None = None,
) -> NotificationEvent:
    event = NotificationEvent(
        user_id=user.id,
        kind=kind,
        title=title,
        body=body,
        icon=icon,
        accent=accent,
        action_label=action_label,
        route_type=route_type,
        route_target_id=route_target_id,
        image_key=image_key,
        image_url=image_url,
    )
    db.add(event)
    db.flush()
    send_after_commit(
        db, user.id, "notification.created", NotificationEventRead.model_validate(event).model_dump(mode="json")
    )
    return event


def _notification_events_query(user: User):
    """A person's own feed.

    Vendor events are filtered out unless the account is an approved vendor
    right now. A shopper whose application is pending, rejected or suspended was
    being shown orders to fulfil and money landing in a vendor wallet they
    cannot reach -- and the Seller Center was simultaneously telling them their
    vendor role was suspended.

    Derived from the kind at read time rather than stored, so this is correct
    for every event already in the table without a backfill, and stays correct
    the moment a vendor is approved or suspended.
    """
    return (
        select(NotificationEvent)
        .where(NotificationEvent.user_id == user.id, *_audience_filter(user))
        .order_by(NotificationEvent.created_at.desc())
    )


def _audience_filter(user: User) -> tuple:
    """The feed's audience rule, shared by the list and both counts.

    The counts used to be unfiltered, so a shopper's badge and `total_count`
    included vendor rows the list then hid (INT-001).

    A rider's withdrawals share their kinds with a shop's, so anything that
    opens in the rider app stays, whatever its kind. So does the answer to a
    shop application: a turned-down applicant is not a vendor, and it is theirs.
    """
    if _is_approved_vendor(user):
        return ()
    return (
        or_(
            NotificationEvent.route_type.like("courier!_%", escape="!"),
            NotificationEvent.kind == "vendor_rejected",
            and_(
                NotificationEvent.kind.notin_(tuple(VENDOR_KINDS)),
                NotificationEvent.kind.not_like("vendor_%"),
                func.coalesce(NotificationEvent.route_type, "").not_like("vendor!_%", escape="!"),
            ),
        ),
    )


def _is_approved_vendor(user: User) -> bool:
    """Approved, not merely once-approved. Suspension takes the feed away too."""
    return getattr(user, "vendor_status", None) == VendorStatus.APPROVED


def _count_notification_events(db: Session, user: User, *, visible_only: bool = False) -> int:
    """Rows for this user. `visible_only` applies the feed's audience rule.

    Bootstrap asks for *all* rows (a shopper holding only vendor rows must not
    be re-seeded on every visit); `total_count` asks for the visible ones.
    """
    filters = _audience_filter(user) if visible_only else ()
    return int(
        db.scalar(
            select(func.count())
            .select_from(NotificationEvent)
            .where(NotificationEvent.user_id == user.id, *filters)
        )
        or 0
    )


def _normalize_notification_key(value: object) -> str:
    return str(value).strip().lower()


def _count_unread_notifications(db: Session, user: User) -> int:
    notification_ids = {
        _normalize_notification_key(notification_id)
        for notification_id in db.scalars(
            select(NotificationEvent.id).where(
                NotificationEvent.user_id == user.id, *_audience_filter(user)
            )
        ).all()
    }
    if not notification_ids:
        return 0

    read_keys = {
        _normalize_notification_key(key)
        for key in list_notification_read_keys(db, user)
    }
    read_notification_count = len(notification_ids.intersection(read_keys))
    return len(notification_ids) - read_notification_count


def _bootstrap_notification_events(db: Session, user: User) -> None:
    create_notification_event(
        db,
        user,
        kind="account_ready",
        title="Your account is ready",
        body="You can browse, place orders, and manage everything from your profile.",
        icon="person-outline",
        accent="neutral",
        action_label="Open profile",
        route_type="profile",
        route_target_id=str(user.id),
    )

    if user.is_verified:
        create_notification_event(
            db,
            user,
            kind="email_verified",
            title="Your email is verified",
            body="You can now use everything on ODOS.",
            icon="mail-outline",
            accent="success",
            action_label="View profile",
            route_type="profile",
            route_target_id=str(user.id),
        )

    recent_orders = list(
        db.scalars(
            select(Order)
            .where(Order.user_id == user.id)
            .order_by(Order.placed_at.desc(), Order.created_at.desc())
            .limit(10)
        ).all()
    )
    for order in recent_orders:
        preview = order_notification_image(order)
        create_notification_event(
            db,
            user,
            kind="order_placed",
            title="Order placed",
            body=f"Order #{order.order_number} was placed.",
            icon="bag-handle-outline",
            accent="neutral",
            action_label="Track order",
            route_type="order",
            route_target_id=str(order.id),
            image_key=preview["image_key"],
            image_url=preview["image_url"],
        )
        if order.status == "delivered":
            create_notification_event(
                db,
                user,
                kind="order_delivered",
                title="Order delivered",
                body=f"Order #{order.order_number} has arrived.",
                icon="checkmark-done-outline",
                accent="success",
                action_label="View receipt",
                route_type="order",
                route_target_id=str(order.id),
                image_key=preview["image_key"],
                image_url=preview["image_url"],
            )
        elif order.status == "cancelled":
            create_notification_event(
                db,
                user,
                kind="order_cancelled",
                title="Order cancelled",
                body=order.cancellation_reason or f"Order #{order.order_number} was cancelled.",
                icon="close-circle-outline",
                accent="warning",
                action_label="Review order",
                route_type="order",
                route_target_id=str(order.id),
                image_key=preview["image_key"],
                image_url=preview["image_url"],
            )

    db.commit()


def list_notification_events_page(
    db: Session,
    user: User,
    *,
    limit: int | None = None,
    offset: int | None = None,
) -> NotificationPageRead:
    resolved_limit, resolved_offset = normalize_notification_page_params(limit, offset)

    if resolved_offset == 0 and _count_notification_events(db, user) == 0:
        _bootstrap_notification_events(db, user)

    rows = list(
        db.scalars(
            _notification_events_query(user).offset(resolved_offset).limit(resolved_limit + 1)
        ).all()
    )
    has_more = len(rows) > resolved_limit
    items = rows[:resolved_limit]

    return NotificationPageRead(
        items=[NotificationEventRead.model_validate(item) for item in items],
        has_more=has_more,
        total_count=_count_notification_events(db, user, visible_only=True),
        unread_count=_count_unread_notifications(db, user),
    )


def list_notification_events(db: Session, user: User) -> list[NotificationEvent]:
    page = list_notification_events_page(db, user, limit=MAX_NOTIFICATION_PAGE_SIZE, offset=0)
    if page.has_more:
        all_items = list(page.items)
        offset = len(all_items)
        while page.has_more:
            page = list_notification_events_page(
                db,
                user,
                limit=MAX_NOTIFICATION_PAGE_SIZE,
                offset=offset,
            )
            all_items.extend(page.items)
            offset += len(page.items)
        return all_items

    return list(page.items)


def list_notification_read_keys(db: Session, user: User) -> list[str]:
    return [
        _normalize_notification_key(key)
        for key in db.scalars(
            select(NotificationRead.notification_key).where(NotificationRead.user_id == user.id)
        ).all()
    ]


def build_notification_read_state(db: Session, user: User) -> dict[str, object]:
    return {
        "read_keys": list_notification_read_keys(db, user),
        "unread_count": _count_unread_notifications(db, user),
    }


def mark_notification_keys_read(
    db: Session,
    user: User,
    keys: list[str],
    *,
    mark_all: bool = False,
) -> list[str]:
    wanted = None if mark_all else {_normalize_notification_key(key) for key in keys}
    # Only their own notices are kept, so nothing else can pile up here.
    own = map(
        _normalize_notification_key,
        db.scalars(select(NotificationEvent.id).where(NotificationEvent.user_id == user.id)),
    )
    fresh = [
        {"id": uuid.uuid4(), "user_id": user.id, "notification_key": key, "read_at": datetime.now(UTC)}
        for key in {*own}.difference(list_notification_read_keys(db, user))
        if wanted is None or key in wanted
    ]
    if fresh:
        # Reading the same notice on two devices at once is still one reading.
        db.execute(pg_insert(NotificationRead).values(fresh).on_conflict_do_nothing())
        db.commit()
    return list_notification_read_keys(db, user)


def register_expo_push_token(
    db: Session, user: User, expo_push_token: str, *, session_key: str | None = None, app: str = "shop"
) -> User:
    token = expo_push_token.strip()
    if not token.startswith(("ExponentPushToken[", "ExpoPushToken[")):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="That isn't a push token."
        )
    # A phone belongs to whoever signed in on it last. Without this the person
    # before them, signed out without a connection, kept sending theirs there.
    db.execute(
        update(User).where(User.expo_push_token == token, User.id != user.id).values(expo_push_token=None)
    )
    db.execute(
        update(User).where(User.rider_push_token == token, User.id != user.id).values(rider_push_token=None)
    )
    if app == "rider":
        user.rider_push_token, user.rider_push_session_key = token, session_key
    # With only the rider app, everything else reaches them there too.
    if app != "rider" or not user.expo_push_token:
        user.expo_push_token, user.push_session_key = token, session_key
    db.commit()
    db.refresh(user)
    return user


def unregister_expo_push_token(db: Session, user: User, *, session_key: str | None = None) -> User:
    if user.rider_push_session_key and user.rider_push_session_key != session_key:
        # The other app is still signed in.
        user.expo_push_token, user.push_session_key = user.rider_push_token, user.rider_push_session_key
    elif user.rider_push_token and user.push_session_key != session_key:
        user.rider_push_token = user.rider_push_session_key = None
    else:
        user.forget_phones()
    db.commit()
    db.refresh(user)
    return user
