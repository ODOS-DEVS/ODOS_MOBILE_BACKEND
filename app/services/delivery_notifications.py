"""In-app notification + push for riders and vendors about delivery work.

One place so every rider-facing message is written the same way: the event is
recorded first (it is the durable part), the push is best effort and never
allowed to fail the action that caused it.
"""

from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.models import User
from app.services.push_service import build_push_data, send_expo_push_notification

logger = logging.getLogger(__name__)


def notify_user(
    db: Session,
    user: User | None,
    *,
    kind: str,
    title: str,
    body: str,
    icon: str = "bicycle-outline",
    accent: str = "neutral",
    action_label: str | None = None,
    route_type: str | None = None,
    route_target_id: str | None = None,
    push_type: str | None = None,
    extra: dict | None = None,
) -> None:
    if user is None:
        return
    try:
        from app.controllers.notification_controller import create_notification_event

        event = create_notification_event(
            db,
            user,
            kind=kind,
            title=title,
            body=body,
            icon=icon,
            accent=accent,
            action_label=action_label,
            route_type=route_type,
            route_target_id=route_target_id,
        )
    except Exception:
        logger.exception("Could not record %s notification for user %s", kind, user.id)
        return
    try:
        send_expo_push_notification(
            user=user,
            title=title,
            body=body,
            data=build_push_data(
                push_type=push_type or kind,
                route_type=route_type,
                route_target_id=route_target_id,
                notification_event=event,
                extra=extra,
            ),
        )
    except Exception:
        logger.exception("Could not push %s to user %s", kind, user.id)
