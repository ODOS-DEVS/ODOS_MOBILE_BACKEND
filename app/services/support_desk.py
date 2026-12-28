"""The ODOS support desk: one shared queue, open to whoever holds the permission.

A support thread names one admin (`vendor_user_id`, the column a shop's owner uses
on a shop chat). That is who has it, not who may see it. Everything that lists,
counts or announces support threads asks here, so a number on the dashboard is
always the number of threads the support page shows.
"""

from __future__ import annotations

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.models import ChatThread, User, UserRole
from app.models.chat import ChatThreadType, SupportChatStatus
from app.services.admin_rbac import has_permission

#: Opening the support page creates the thread before anything is written, so a
#: thread with no message is somebody who looked, not somebody who is waiting.
ON_THE_DESK = (ChatThread.thread_type == ChatThreadType.SUPPORT, ChatThread.last_message_at.is_not(None))


def desk_threads() -> Select[tuple[ChatThread]]:
    return select(ChatThread).where(*ON_THE_DESK)


def count_waiting(db: Session) -> int:
    return int(
        db.scalar(
            select(func.count(ChatThread.id)).where(
                *ON_THE_DESK, ChatThread.support_status == SupportChatStatus.WAITING_ON_ADMIN
            )
        )
        or 0
    )


def desk_admins(db: Session, permission: str = "support.view") -> list[User]:
    """Active admins holding the permission, longest-standing first."""
    admins = db.scalars(
        select(User)
        .where(User.role == UserRole.ADMIN, User.is_active.is_(True), User.deleted_at.is_(None))
        .order_by(User.created_at, User.id)
    ).all()
    return [admin for admin in admins if has_permission(db, admin, permission)]


def admin_for_new_thread(db: Session) -> User | None:
    """Whoever can answer and has the fewest threads still open."""
    able = desk_admins(db, "support.respond")
    if not able:
        return None
    open_threads = dict(
        db.execute(
            select(ChatThread.vendor_user_id, func.count(ChatThread.id))
            .where(*ON_THE_DESK, ChatThread.support_status != SupportChatStatus.RESOLVED)
            .group_by(ChatThread.vendor_user_id)
        ).all()
    )
    return min(able, key=lambda admin: open_threads.get(admin.id, 0))


def can_answer(db: Session, user: User | None) -> bool:
    return bool(user and user.is_active and has_permission(db, user, "support.respond"))
