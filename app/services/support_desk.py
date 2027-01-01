"""The ODOS support desk: one shared queue, open to whoever holds the permission.

People write in by chat or by email; both are on this desk.

A support thread names one admin (`vendor_user_id`, the column a shop's owner uses
on a shop chat). That is who has it, not who may see it. Everything that lists,
counts or announces support threads asks here, so a number on the dashboard is
always the number of threads the support page shows.
"""

from __future__ import annotations

import uuid
from collections import Counter

from fastapi import HTTPException, status
from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.models import ChatThread, User, UserRole
from app.models.chat import ChatThreadType, SupportChatStatus
from app.models.support_email import RESOLVED, WAITING_ON_ADMIN, SupportEmailThread
from app.services.admin_rbac import has_permission, is_super_admin

#: Opening the support page creates the thread before anything is written, so a
#: thread with no message is somebody who looked, not somebody who is waiting.
ON_THE_DESK = (ChatThread.thread_type == ChatThreadType.SUPPORT, ChatThread.last_message_at.is_not(None))

#: Spam and newsletters are kept to one side: listed, but nobody is waiting.
EMAIL_ON_THE_DESK = SupportEmailThread.set_aside.is_(None)


def desk_threads() -> Select[tuple[ChatThread]]:
    return select(ChatThread).where(*ON_THE_DESK)


def count_waiting(db: Session) -> int:
    return _count_waiting_chats(db) + int(
        db.scalar(
            select(func.count(SupportEmailThread.id)).where(
                EMAIL_ON_THE_DESK, SupportEmailThread.status == WAITING_ON_ADMIN
            )
        )
        or 0
    )


def _count_waiting_chats(db: Session) -> int:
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


def open_threads(db: Session) -> Counter:
    """How many conversations each admin has open, chats and emails together."""
    chats = db.execute(
        select(ChatThread.vendor_user_id, func.count(ChatThread.id))
        .where(*ON_THE_DESK, ChatThread.support_status != SupportChatStatus.RESOLVED)
        .group_by(ChatThread.vendor_user_id)
    ).all()
    emails = db.execute(
        select(SupportEmailThread.assigned_admin_user_id, func.count(SupportEmailThread.id))
        .where(EMAIL_ON_THE_DESK, SupportEmailThread.status != RESOLVED)
        .group_by(SupportEmailThread.assigned_admin_user_id)
    ).all()
    return Counter(dict(chats)) + Counter(dict(emails))


def admin_for_new_thread(db: Session) -> User | None:
    """Whoever can answer and has the fewest conversations still open.

    A super admin can answer because they can do everything, not because it is
    their job, so they are only given one when nobody else is on the desk.
    """
    able = desk_admins(db, "support.respond")
    if not able:
        return None
    team = [admin for admin in able if not is_super_admin(admin)] or able
    busy = open_threads(db)
    return min(team, key=lambda admin: busy[admin.id])


def can_answer(db: Session, user: User | None) -> bool:
    return bool(user and user.is_active and has_permission(db, user, "support.respond"))


def colleague_to_assign(db: Session, user: User, admin_user_id: uuid.UUID) -> User:
    """Who a conversation is being given to. Taking one yourself needs only the
    right to answer; giving it to somebody else is the manager's."""
    needed = "support.respond" if admin_user_id == user.id else "support.manage"
    if user.role != UserRole.ADMIN or not has_permission(db, user, needed):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Your role can't pass conversations to other people."
        )
    colleague = db.get(User, admin_user_id)
    if not can_answer(db, colleague):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="That person can't answer support messages."
        )
    return colleague
