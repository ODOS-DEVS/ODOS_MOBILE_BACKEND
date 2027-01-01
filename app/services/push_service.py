from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor

import requests
from sqlalchemy import update

from app.models import NotificationEvent, Order, User

logger = logging.getLogger(__name__)

EXPO_PUSH_ENDPOINT = "https://exp.host/--/api/v2/push/send"
VENDOR_ORDER_SOUND = "vendor_order.wav"


def customer_order_status_push_copy(
    *,
    order_number: str,
    vendor_status: str,
    tracking_eta: str | None = None,
) -> tuple[str, str]:
    copies = {
        "pending": (
            "Order received",
            f"Order #{order_number} is waiting for the shop to confirm.",
        ),
        "confirmed": (
            "Order confirmed",
            f"Order #{order_number} was confirmed by the shop.",
        ),
        "processing": (
            "Order being prepared",
            f"Order #{order_number} is being prepared.",
        ),
        "ready": (
            "Order ready",
            f"Order #{order_number} is ready.",
        ),
        "out_for_delivery": (
            "Out for delivery 🚚",
            f"Order #{order_number} is on the way! Tap to view your delivery code.",
        ),
        "delivered": (
            "Order delivered",
            f"Order #{order_number} has been delivered.",
        ),
        "cancelled": (
            "Order cancelled",
            f"Order #{order_number} was cancelled.",
        ),
    }
    title, body = copies.get(
        vendor_status,
        (
            "Order update",
            f"Order #{order_number} is now {vendor_status.replace('_', ' ')}.",
        ),
    )
    if tracking_eta and vendor_status not in {"delivered", "cancelled", "out_for_delivery"}:
        body = f"{body.rstrip('.')}. {tracking_eta}"
    return title, body


def dispatch_customer_order_push(
    *,
    user: User,
    title: str,
    body: str,
    order: Order,
    notification_event: NotificationEvent | None = None,
) -> None:
    try:
        send_expo_push_notification(
            user=user,
            title=title,
            body=body,
            data=build_push_data(
                push_type="order_update",
                route_type="order",
                route_target_id=str(order.id),
                notification_event=notification_event,
                extra={
                    "orderId": str(order.id),
                    "status": order.status,
                    "vendorStatus": order.vendor_status,
                },
            ),
        )
    except Exception:
        logger.exception("Failed to send order push for %s", order.id)


def dispatch_customer_return_push(
    *,
    user: User,
    title: str,
    body: str,
    order_id,
    notification_event: NotificationEvent | None = None,
) -> None:
    try:
        send_expo_push_notification(
            user=user,
            title=title,
            body=body,
            data=build_push_data(
                push_type="return_update",
                route_type="order",
                route_target_id=str(order_id),
                notification_event=notification_event,
                extra={"orderId": str(order_id)},
            ),
        )
    except Exception:
        logger.exception("Failed to send return push for order %s", order_id)


def build_push_data(
    *,
    push_type: str,
    route_type: str | None = None,
    route_target_id: str | None = None,
    notification_event: NotificationEvent | None = None,
    extra: dict | None = None,
) -> dict:
    data: dict = {"type": push_type}

    if route_type:
        data["routeType"] = route_type
    if route_target_id:
        data["routeTargetId"] = route_target_id
    if notification_event is not None:
        data["notificationId"] = str(notification_event.id)
        data["kind"] = notification_event.kind
    if extra:
        data.update(extra)

    return data


#: The rider app's own ring, bundled with it, so a request is heard from a pocket.
RIDER_REQUEST_SOUND = "request.wav"
RIDER_REQUEST_CHANNEL = "requests"


def can_receive_vendor_order_alerts(user: User) -> bool:
    notify_orders = getattr(user, "vendor_notify_orders", None)
    if notify_orders is None:
        notify_orders = user.vendor_order_notifications
    return bool(
        user.expo_push_token
        and user.allow_notifications
        and notify_orders
    )


def vendor_wants_order_notify(user: User) -> bool:
    notify_orders = getattr(user, "vendor_notify_orders", None)
    if notify_orders is None:
        return bool(user.vendor_order_notifications)
    return bool(notify_orders)


def vendor_wants_payout_notify(user: User) -> bool:
    return bool(getattr(user, "vendor_notify_payouts", True))


def vendor_wants_review_notify(user: User) -> bool:
    return bool(getattr(user, "vendor_notify_reviews", True))


def can_receive_vendor_chat_alerts(user: User) -> bool:
    return bool(
        user.expo_push_token and user.allow_notifications and user.store_notifications
    )


#: What the "Deals and vouchers" switch turns off. The in-app notice still comes.
DEAL_PUSH_TYPES = frozenset({"price_drop", "flash_sale_starting", "voucher_expiring_soon"})


def send_expo_push_notification(
    *,
    user: User,
    title: str,
    body: str,
    data: dict | None = None,
    channel_id: str = "default",
    sound: str = "default",
) -> None:
    if not user.expo_push_token or not user.allow_notifications:
        return
    if (data or {}).get("type") in DEAL_PUSH_TYPES and not user.discount_notifications:
        return

    payload = {
        "to": user.expo_push_token,
        "title": title,
        "body": body,
        "data": data or {},
        "sound": sound,
        "priority": "high",
        "channelId": channel_id,
    }

    _send_later(_post_to_expo, payload, user_id=user.id)


#: Expo can take seconds to answer. Nobody's request waits for it.
_SENDERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="push")


def _send_later(job, *args, **kwargs) -> None:
    _SENDERS.submit(job, *args, **kwargs)


def _post_to_expo(payload: dict, *, user_id) -> None:
    try:
        response = _ask_expo(payload)
        if response.status_code >= 400:
            logger.warning("Expo push send failed for user %s with status %s: %s", user_id, response.status_code, response.text)
            return
        # A 200 can still carry a refusal for the phone itself.
        ticket = (response.json() or {}).get("data") or {}
        if ticket.get("status") != "error":
            return
        reason = (ticket.get("details") or {}).get("error")
        logger.warning("Expo refused a push for user %s: %s %s", user_id, reason, ticket.get("message"))
        if reason == "DeviceNotRegistered":
            _forget_token(payload["to"])
    except Exception:
        logger.exception("Push to user %s failed", user_id)


def _forget_token(token: str) -> None:
    """The app was removed from that phone."""
    from app.core.database import SessionLocal

    with SessionLocal() as db:
        db.execute(update(User).where(User.expo_push_token == token).values(expo_push_token=None, push_session_key=None))
        db.execute(update(User).where(User.rider_push_token == token).values(rider_push_token=None, rider_push_session_key=None))
        db.commit()


def _ask_expo(payload: dict) -> requests.Response:
    return requests.post(
        EXPO_PUSH_ENDPOINT,
        headers={
            "accept": "application/json",
            "content-type": "application/json",
        },
        json=payload,
        timeout=15,
    )


def can_receive_customer_chat_alerts(user: User) -> bool:
    return bool(
        user.expo_push_token and user.allow_notifications and user.store_notifications
    )


def send_vendor_order_push(
    *,
    user: User,
    title: str,
    body: str,
    data: dict | None = None,
) -> None:
    if not can_receive_vendor_order_alerts(user):
        return

    send_expo_push_notification(
        user=user,
        title=title,
        body=body,
        data=data,
        channel_id="vendor-orders",
        sound=VENDOR_ORDER_SOUND,
    )


def send_vendor_chat_push(
    *,
    user: User,
    title: str,
    body: str,
    data: dict | None = None,
) -> None:
    if not can_receive_vendor_chat_alerts(user):
        return

    send_expo_push_notification(
        user=user,
        title=title,
        body=body,
        data=data,
        channel_id="vendor-chats",
        sound="default",
    )


def send_customer_chat_push(
    *,
    user: User,
    title: str,
    body: str,
    data: dict | None = None,
) -> None:
    if not can_receive_customer_chat_alerts(user):
        return

    send_expo_push_notification(
        user=user,
        title=title,
        body=body,
        data=data,
        channel_id="customer-chats",
        sound="default",
    )
