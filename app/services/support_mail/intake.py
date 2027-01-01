"""Puts an email into the conversation it belongs to.

Safe to run twice on the same email: the Message-ID is unique.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import datetime, timedelta
from pathlib import PurePosixPath

from sqlalchemy import func, select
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
from app.services.media_service import remove_private_document, store_private_file
from app.services.support_desk import admin_for_new_thread, can_answer
from app.services.support_mail.parsing import IncomingEmail, one_line, plain_subject

logger = logging.getLogger(__name__)

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
#: The rest are listed, and are in Gmail.
MAX_FILES_KEPT = 20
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

    Its files are kept first, with `keep_files`, because that is slow and this
    holds the conversation still. The caller commits.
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
    if outbound and not others:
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
            customer_name=mail.from_name or (None if customer_email else "Unknown sender"),
            customer_user_id=account.id if account else None,
            set_aside=SPAM if in_spam else AUTOMATIC if mail.automatic else None,
            unread_count=0,
            message_count=0,
            last_message_at=received_at,
        )
        db.add(thread)
    elif in_spam and not thread.set_aside and mail.sender_confirmed and mail.from_email == thread.customer_email:
        # Gmail's spam filter caught somebody we are already talking to.
        in_spam = False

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
        in_spam=in_spam,
        sent_at=received_at,
    )
    message.attachments = [
        SupportEmailAttachment(
            position=position,
            filename=file.filename,
            content_type=file.content_type,
            size=len(file.data),
            storage_key=file.storage_key,
        )
        for position, file in enumerate(mail.attachments)
    ]
    db.add(message)
    thread.message_count += 1

    if outbound:
        # Read after an email the customer wrote later, it doesn't answer that one.
        later = select(func.min(SupportEmailMessage.sent_at), func.count()).where(
            SupportEmailMessage.thread_id == thread.id,
            SupportEmailMessage.direction == INBOUND,
            SupportEmailMessage.sent_at > received_at,
        )
        since, unanswered = db.execute(later).one()
        mark_answered(thread, message, waiting_since=since, unanswered=unanswered)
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
    if not customer_email:
        return None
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


def mark_answered(
    thread: SupportEmailThread,
    message: SupportEmailMessage,
    *,
    waiting_since: datetime | None = None,
    unanswered: int = 0,
) -> None:
    """A reply reached the customer: how long they waited, and that they no longer are.

    Unless they have written again since, which the reply could not have answered.
    """
    if thread.waiting_since:
        message.answered_after_seconds = max(0, int((message.sent_at - thread.waiting_since).total_seconds()))
    touch(thread, message)
    thread.status = WAITING_ON_ADMIN if unanswered else WAITING_ON_CUSTOMER
    thread.set_aside = None
    thread.waiting_since = waiting_since
    thread.resolved_at = None
    thread.unread_count = unanswered


def _taken_out_of_spam(db: Session, message: SupportEmailMessage, in_spam: bool) -> SupportEmailThread | None:
    """Somebody pressed "Not spam" in Gmail, so the same email came back in the inbox."""
    if in_spam or not message.in_spam:
        return None
    message.in_spam = False
    thread = _locked(db, message.thread_id)
    thread.unread_count = max(0, thread.unread_count - 1)  # Counted when it first came.
    _mark_received(db, thread, message, automatic=False, in_spam=False)
    db.flush()
    return thread


def _locked(db: Session, thread_id: uuid.UUID) -> SupportEmailThread:
    return db.scalars(
        select(SupportEmailThread)
        .where(SupportEmailThread.id == thread_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def return_to_queue(db: Session, thread: SupportEmailThread, now: datetime) -> None:
    thread.set_aside = None
    if thread.status == WAITING_ON_ADMIN:
        thread.waiting_since = thread.waiting_since or thread.last_message_at
        give_to_someone(db, thread, now)


def private_filename(name: str) -> str:
    extension = re.sub(r"[^a-z0-9.]", "", PurePosixPath(name).suffix.lower())[:10]
    return safe_upload_filename(name, extension)


def is_stored(db: Session, message_id: str) -> bool:
    return db.scalar(select(SupportEmailMessage.id).where(SupportEmailMessage.message_id == message_id)) is not None


def keep_files(mail: IncomingEmail) -> None:
    """A file we can't keep is still listed, and is still in Gmail."""
    for file in mail.attachments[:MAX_FILES_KEPT]:
        if len(file.data) > MAX_ATTACHMENT_BYTES:
            continue
        try:
            file.storage_key = asyncio.run(
                store_private_file(file.data, private_filename(file.filename), file.content_type, ATTACHMENT_FOLDER)
            )
        except Exception as exc:
            logger.warning("A support email attachment could not be stored (%s)", type(exc).__name__)


def discard_files(mail: IncomingEmail) -> None:
    """The email wasn't stored after all, so nothing would ever point at its files."""
    for file in mail.attachments:
        if file.storage_key:
            remove_private_document(file.storage_key)
            file.storage_key = None
