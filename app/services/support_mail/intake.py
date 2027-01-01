"""Puts an email into the conversation it belongs to.

Safe to run twice on the same email: the Message-ID is unique.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from pathlib import PurePosixPath

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.support_email import (
    AUTOMATIC,
    INBOUND,
    OUTBOUND,
    SENT,
    SPAM,
    WAITING_ON_ADMIN,
    WAITING_ON_CUSTOMER,
    SupportEmailAttachment,
    SupportEmailMessage,
    SupportEmailThread,
)
from app.models.user import User
from app.services.email_design import support_email
from app.services.image_validation import safe_upload_filename
from app.services.media_service import store_private_file
from app.services.support_desk import admin_for_new_thread, can_answer
from app.services.support_mail.parsing import IncomingAttachment, IncomingEmail, one_line, plain_subject

logger = logging.getLogger(__name__)

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
#: A new email with the same subject joins the last conversation within this time.
SAME_SUBJECT_WITHIN = timedelta(days=30)
ATTACHMENT_FOLDER = "support/email"


def our_addresses() -> set[str]:
    return {address.strip().lower() for address in (support_email(), settings.support_mailbox_user) if address.strip()}


def find_account(db: Session, email: str) -> User | None:
    """The ODOS account that proved it owns this address."""
    return db.scalar(
        select(User).where(
            User.email == email.strip().lower(), User.is_verified.is_(True), User.deleted_at.is_(None)
        )
    )


def store_email(
    db: Session, mail: IncomingEmail, *, received_at: datetime, in_spam: bool = False
) -> SupportEmailThread | None:
    """The conversation this email changed, or None when there was nothing to do.

    The caller commits.
    """
    known = db.scalar(select(SupportEmailMessage).where(SupportEmailMessage.message_id == mail.message_id))
    if known:
        return _taken_out_of_spam(db, known, in_spam)

    ours = our_addresses()
    from_us = mail.from_email in ours
    # Gmail judges what arrives, never what it sends. So with a verdict this came
    # from outside: our own email coming back, or a stranger using our address.
    outbound = from_us and mail.sender_confirmed is None
    if from_us and mail.sender_confirmed:
        return None
    in_spam = in_spam or (from_us and not outbound)
    others = [address for address in mail.recipients if address not in ours]
    if not mail.from_email or (outbound and not others):
        return None

    customer_email = others[0] if outbound else mail.from_email
    thread = _find_thread(db, mail, customer_email, received_at)
    if thread is None:
        if outbound:
            # Somebody at ODOS writing to a person who never wrote in. Not a support request.
            return None
        account = find_account(db, customer_email)
        thread = SupportEmailThread(
            subject=mail.subject,
            customer_email=customer_email,
            customer_name=mail.from_name,
            customer_user_id=account.id if account else None,
            set_aside=SPAM if in_spam else AUTOMATIC if mail.automatic else None,
            unread_count=0,
            last_message_at=received_at,
        )
        db.add(thread)

    message = SupportEmailMessage(
        thread=thread,
        direction=OUTBOUND if outbound else INBOUND,
        message_id=mail.message_id,
        references=mail.references,
        from_name=mail.from_name,
        from_email=mail.from_email,
        reply_to=mail.reply_to,
        copied_to=[address for address in mail.copied_to if address not in ours],
        body=mail.body,
        quoted=mail.quoted,
        sender_confirmed=None if outbound else mail.sender_confirmed,
        delivery=SENT if outbound else None,
        sent_at=received_at,
    )
    message.attachments = [_keep(position, file) for position, file in enumerate(mail.attachments)]
    db.add(message)

    if outbound:
        mark_answered(thread, message)
    else:
        _mark_received(db, thread, message, automatic=mail.automatic, in_spam=in_spam)
    db.flush()
    return thread


def _find_thread(
    db: Session, mail: IncomingEmail, customer_email: str, received_at: datetime
) -> SupportEmailThread | None:
    if mail.references:
        thread = db.scalar(
            select(SupportEmailThread)
            .join(SupportEmailMessage)
            .where(SupportEmailMessage.message_id.in_(mail.references))
            .order_by(SupportEmailMessage.sent_at.desc())
            .limit(1)
            .with_for_update(of=SupportEmailThread)
        )
        if thread:
            return thread
    recent = db.scalars(
        select(SupportEmailThread)
        .where(
            SupportEmailThread.customer_email == customer_email,
            SupportEmailThread.last_message_at >= received_at - SAME_SUBJECT_WITHIN,
        )
        .order_by(SupportEmailThread.last_message_at.desc())
        .with_for_update()
    ).all()
    wanted = plain_subject(mail.subject)
    return next((thread for thread in recent if plain_subject(thread.subject) == wanted), None)


def _mark_received(
    db: Session, thread: SupportEmailThread, message: SupportEmailMessage, *, automatic: bool, in_spam: bool
) -> None:
    touch(thread, message)
    thread.unread_count += 1
    if automatic or in_spam:
        # An out-of-office note is not the customer writing again.
        return
    thread.set_aside = None
    thread.status = WAITING_ON_ADMIN
    thread.resolved_at = None
    thread.waiting_since = thread.waiting_since or message.sent_at
    give_to_someone(db, thread, message.sent_at)


def give_to_someone(db: Session, thread: SupportEmailThread, now: datetime) -> None:
    """Make sure the person who has it can still answer it."""
    if thread.assigned_admin_user_id and can_answer(db, db.get(User, thread.assigned_admin_user_id)):
        return
    admin = admin_for_new_thread(db)
    thread.assigned_admin_user_id = admin.id if admin else None
    thread.assigned_admin_at = now if admin else None


def touch(thread: SupportEmailThread, message: SupportEmailMessage) -> None:
    thread.last_message_at = max(thread.last_message_at, message.sent_at)
    words = one_line(message.body or message.quoted, 300)
    thread.last_message_text = words or ("Sent a file" if message.attachments else "")


def mark_answered(thread: SupportEmailThread, message: SupportEmailMessage) -> None:
    """A reply reached the customer: how long they waited, and that they no longer are."""
    if thread.waiting_since:
        message.answered_after_seconds = max(0, int((message.sent_at - thread.waiting_since).total_seconds()))
    touch(thread, message)
    thread.status = WAITING_ON_CUSTOMER
    thread.set_aside = None
    thread.waiting_since = None
    thread.resolved_at = None
    thread.unread_count = 0


def _taken_out_of_spam(db: Session, message: SupportEmailMessage, in_spam: bool) -> SupportEmailThread | None:
    """Somebody pressed "Not spam" in Gmail, so the same email came back in the inbox."""
    thread = message.thread
    if in_spam or thread.set_aside != SPAM:
        return None
    return_to_queue(db, thread, thread.last_message_at)
    return thread


def return_to_queue(db: Session, thread: SupportEmailThread, now: datetime) -> None:
    thread.set_aside = None
    if thread.status == WAITING_ON_ADMIN:
        thread.waiting_since = thread.waiting_since or thread.last_message_at
        give_to_someone(db, thread, now)


def private_filename(name: str) -> str:
    extension = re.sub(r"[^a-z0-9.]", "", PurePosixPath(name).suffix.lower())[:10]
    return safe_upload_filename(name, extension)


def _keep(position: int, file: IncomingAttachment) -> SupportEmailAttachment:
    """A file we can't keep is still listed, and is still in Gmail."""
    key = None
    if len(file.data) <= MAX_ATTACHMENT_BYTES:
        try:
            key = asyncio.run(
                store_private_file(file.data, private_filename(file.filename), file.content_type, ATTACHMENT_FOLDER)
            )
        except Exception as exc:
            logger.warning("A support email attachment could not be stored (%s)", type(exc).__name__)
    return SupportEmailAttachment(
        position=position,
        filename=file.filename,
        content_type=file.content_type,
        size=len(file.data),
        storage_key=key,
    )
