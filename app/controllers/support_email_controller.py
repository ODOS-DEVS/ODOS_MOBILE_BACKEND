"""Reading and answering support email from the admin."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

from fastapi import HTTPException, UploadFile, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.models import Order, SystemEventLog, User
from app.models.support_email import (
    FAILED,
    INBOUND,
    OUTBOUND,
    RESOLVED,
    SENDING,
    SENT,
    SPAM,
    UNCONFIRMED,
    WAITING_ON_ADMIN,
    SupportEmailAttachment,
    SupportEmailMessage,
    SupportEmailThread,
    SupportMailboxFolder,
    SupportSavedReply,
)
from app.schemas.support_email import (
    SupportCustomerOrderRead,
    SupportCustomerRead,
    SupportDeskPersonRead,
    SupportDeskRead,
    SupportEmailAttachmentRead,
    SupportEmailDetailRead,
    SupportEmailEarlierRead,
    SupportEmailHistoryRead,
    SupportEmailMessageRead,
    SupportEmailThreadRead,
    SupportMailboxRead,
    SupportSavedReplyWrite,
)
from app.services.admin_rbac import has_permission
from app.services.email_design import support_email
from app.services.event_log_service import record_admin_event
from app.services.media_service import fetch_private_document, store_private_file
from app.services.realtime_service import realtime_manager
from app.services.support_desk import EMAIL_ON_THE_DESK, colleague_to_assign, desk_admins, open_threads
from app.services.support_mail import sending
from app.services.support_mail.intake import (
    ATTACHMENT_FOLDER,
    find_account,
    give_to_someone,
    mark_answered,
    private_filename,
    return_to_queue,
)
from app.services.support_mail.parsing import clean, one_line, plain_subject

logger = logging.getLogger(__name__)

RECENT_LIMIT = 300
MAX_REPLY_CHARS = 10_000
MAX_FILES = 5
#: Together. The mail service turns away anything much larger once it is encoded.
MAX_FILES_BYTES = 12 * 1024 * 1024
#: A reply still "sending" after this was cut off, so nobody knows if it went.
SENDING_TIMEOUT = timedelta(minutes=2)
#: The mailbox is read every minute. Silence this long means it has stopped.
MAILBOX_SILENCE = timedelta(minutes=10)
FIGURES_OVER = timedelta(days=30)
ENTITY = "support_email"

SENDABLE = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".txt": "text/plain",
}
#: Shown in the page. Everything else is only ever downloaded: a file from a
#: stranger must not open inside the admin.
VIEWABLE = {"image/jpeg", "image/png", "image/gif", "image/webp", "application/pdf"}


# --- Reading -----------------------------------------------------------------


def list_threads(db: Session, *, search: str | None = None) -> list[SupportEmailThreadRead]:
    """Everyone waiting, however long ago they wrote, then the most recent."""
    base = select(SupportEmailThread).options(selectinload(SupportEmailThread.assigned_admin))
    if term := clean(search or "").strip():
        like = f"%{term.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')}%"
        said = select(SupportEmailMessage.thread_id).where(SupportEmailMessage.body.ilike(like))
        base = base.where(
            or_(
                SupportEmailThread.subject.ilike(like),
                SupportEmailThread.customer_email.ilike(like),
                SupportEmailThread.customer_name.ilike(like),
                SupportEmailThread.id.in_(said),
            )
        )
    newest_first = SupportEmailThread.last_message_at.desc()
    waiting = db.scalars(
        base.where(EMAIL_ON_THE_DESK, SupportEmailThread.status == WAITING_ON_ADMIN).order_by(newest_first)
    ).all()
    recent = db.scalars(base.order_by(newest_first).limit(RECENT_LIMIT)).all()
    threads = {thread.id: thread for thread in (*waiting, *recent)}
    return [_thread_read(t) for t in sorted(threads.values(), key=lambda t: t.last_message_at, reverse=True)]


def open_thread(db: Session, user: User, thread_id: uuid.UUID) -> SupportEmailDetailRead:
    thread = _load(db, thread_id)
    if thread.unread_count and has_permission(db, user, "support.respond"):
        thread.unread_count = 0
        db.commit()
        announce(db, thread)
    return _detail(db, user, thread)


def read_attachment(db: Session, attachment_id: uuid.UUID) -> tuple[bytes, str, str, bool]:
    """(the file, its type, its name, whether the page may show it)."""
    file = db.get(SupportEmailAttachment, attachment_id)
    if not file or not file.storage_key:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="That file isn't kept here. Open the email in Gmail."
        )
    key, kind, name = file.storage_key, file.content_type.lower(), file.filename
    db.rollback()  # The download can be slow, and a database connection is scarcer than a thread.
    data, _ = asyncio.run(fetch_private_document(key))
    viewable = kind in VIEWABLE and _looks_like(kind, data)
    return data, kind if viewable else "application/octet-stream", name, viewable


def desk(db: Session) -> SupportDeskRead:
    since = datetime.now(UTC) - FIGURES_OVER
    middle = func.percentile_cont(0.5).within_group(SupportEmailMessage.answered_after_seconds)
    answered = (
        SupportEmailMessage.direction == OUTBOUND,
        SupportEmailMessage.delivery == SENT,
        SupportEmailMessage.sent_at >= since,
    )
    figures = {
        author: (count, typical)
        for author, count, typical in db.execute(
            select(SupportEmailMessage.author_user_id, func.count(SupportEmailMessage.id), middle)
            .where(*answered)
            .group_by(SupportEmailMessage.author_user_id)
        ).all()
    }
    busy = open_threads(db)
    return SupportDeskRead(
        people=[
            SupportDeskPersonRead(
                id=admin.id,
                name=admin.full_name,
                open_conversations=busy[admin.id],
                replies=figures.get(admin.id, (0, None))[0],
                typical_reply_seconds=_seconds(figures.get(admin.id, (0, None))[1]),
            )
            for admin in desk_admins(db, "support.respond")
        ],
        typical_reply_seconds=_seconds(db.scalar(select(middle).where(*answered))),
        oldest_waiting_since=db.scalar(
            select(func.min(SupportEmailThread.waiting_since)).where(
                EMAIL_ON_THE_DESK, SupportEmailThread.status == WAITING_ON_ADMIN
            )
        ),
        mailbox=_mailbox(db),
    )


def _mailbox(db: Session) -> SupportMailboxRead:
    folder = db.get(SupportMailboxFolder, "all")
    connected = settings.support_mailbox_is_configured
    problem, since = (folder.problem, folder.problem_since) if folder else (None, None)
    checked = folder.checked_at if folder else None
    if connected and not problem and checked and datetime.now(UTC) - checked > MAILBOX_SILENCE:
        problem, since = "New emails have stopped arriving here.", checked
    return SupportMailboxRead(
        connected=connected,
        address=support_email(),
        checked_at=checked,
        problem=problem if connected else None,
        problem_since=since if connected else None,
    )


# --- Answering ---------------------------------------------------------------


def reply(
    db: Session,
    user: User,
    thread_id: uuid.UUID,
    *,
    body: str,
    client_key: str,
    seen_count: int,
    files: list[UploadFile],
) -> SupportEmailDetailRead:
    words = clean(body).strip()
    if not words:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Write a reply first.")
    if len(words) > MAX_REPLY_CHARS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"That reply is too long. Keep it under {MAX_REPLY_CHARS:,} characters.",
        )
    names = [one_line(file.filename or "", 200) or "file" for file in files]
    if _already_sent(db, client_key, thread_id, words, names):
        return _detail(db, user, _load(db, thread_id))
    thread = _load(db, thread_id)
    if not thread.customer_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This email came without an address to answer. Open it in the support Gmail.",
        )
    _refuse_if_out_of_date(db, thread, seen_count)
    attachments = _keep_files(files)

    # Again, now that nobody else can add to it.
    thread = _load(db, thread_id, lock=True)
    _refuse_if_out_of_date(db, thread, seen_count)
    message = SupportEmailMessage(
        thread_id=thread.id,
        direction=OUTBOUND,
        message_id=sending.new_message_id(),
        from_name=sending.SENDER_NAME,
        from_email=support_email(),
        body=words,
        author_user_id=user.id,
        delivery=SENDING,
        client_key=client_key,
        sent_at=datetime.now(UTC),
        attachments=attachments,
    )
    db.add(message)
    thread.message_count += 1
    if not thread.assigned_admin_user_id:
        thread.assigned_admin_user_id, thread.assigned_admin_at = user.id, message.sent_at
    try:
        db.commit()
    except IntegrityError:
        # The same press of Send, arriving twice at once.
        db.rollback()
        _already_sent(db, client_key, thread_id, words, names)
        return _detail(db, user, _load(db, thread_id))
    _deliver(db, user, message.id)
    return _detail(db, user, _load(db, thread_id))


def send_again(
    db: Session, user: User, thread_id: uuid.UUID, message_id: uuid.UUID, *, seen_count: int
) -> SupportEmailDetailRead:
    thread = _load(db, thread_id, lock=True)
    message = db.get(SupportEmailMessage, message_id)
    if not message or message.thread_id != thread.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That reply was not found.")
    if _delivery_of(message) not in (FAILED, UNCONFIRMED):
        db.rollback()
        return _detail(db, user, _load(db, thread_id))
    _refuse_if_out_of_date(db, thread, seen_count)
    message.delivery, message.delivery_problem, message.sent_at = SENDING, None, datetime.now(UTC)
    db.commit()
    _deliver(db, user, message.id)
    return _detail(db, user, _load(db, thread_id))


def _deliver(db: Session, user: User, message_id: uuid.UUID) -> None:
    """Sends outside any transaction, then records what happened."""
    message = db.get(SupportEmailMessage, message_id)
    thread = message.thread
    received = db.scalars(
        select(SupportEmailMessage)
        .where(SupportEmailMessage.thread_id == thread.id, SupportEmailMessage.direction == INBOUND)
        .order_by(SupportEmailMessage.sent_at.desc())
    ).all()
    asked, answering = (received[0] if received else None), [email.id for email in received]
    subject = thread.subject or "Your message to ODOS"
    author = message.author or user
    mail = sending.OutgoingEmail(
        to_email=thread.customer_email,
        to_name=thread.customer_name,
        subject=subject if plain_subject(subject) != " ".join(subject.split()).casefold() else f"Re: {subject}",
        body=message.body,
        signed_by=(author.full_name or "").split(" ")[0] or "The team",
        message_id=message.message_id,
        answers=asked.message_id if asked else None,
        references=asked.references if asked else [],
        quoting=_quoting(asked) if asked and asked.body else None,
    )
    kept = [(file.filename, file.content_type, file.storage_key) for file in message.attachments]
    thread_id = thread.id
    db.commit()

    outcome, problem, sent_as = SENT, None, mail.message_id
    try:
        mail.files = [(name, kind, asyncio.run(fetch_private_document(key))[0]) for name, kind, key in kept]
        sent_as = sending.send(mail)
    except sending.NotSent as exc:
        outcome, problem = FAILED, str(exc)
    except sending.MayHaveBeenSent:
        outcome = UNCONFIRMED
        problem = "The connection dropped while sending, so the customer may or may not have it."
    except HTTPException:
        outcome, problem = FAILED, "An attached file couldn't be read."
    except Exception:
        logger.exception("A support reply could not be sent")
        outcome, problem = FAILED, "Something went wrong here."

    thread = _load(db, thread_id, lock=True)
    message = db.get(SupportEmailMessage, message_id)
    message.delivery, message.delivery_problem, message.message_id = outcome, problem, sent_as
    if outcome == SENT:
        message.sent_at = datetime.now(UTC)
        # Anything that came in while this was on its way is still unanswered.
        since, unanswered = db.execute(
            select(func.min(SupportEmailMessage.sent_at), func.count()).where(
                SupportEmailMessage.thread_id == thread_id,
                SupportEmailMessage.direction == INBOUND,
                SupportEmailMessage.id.not_in(answering),
            )
        ).one()
        mark_answered(thread, message, waiting_since=since, unanswered=unanswered)
    _audit(db, user, thread, "support_email.reply", outcome=outcome)
    db.commit()
    announce(db, thread)


def _quoting(asked: SupportEmailMessage) -> tuple[str, str]:
    when = f"{asked.sent_at.astimezone(UTC):%-d %B %Y at %H:%M}"  # Ghana keeps UTC all year.
    return f"On {when}, {asked.from_name or asked.from_email} wrote:", asked.body[:MAX_REPLY_CHARS]


def _keep_files(files: list[UploadFile]) -> list[SupportEmailAttachment]:
    if len(files) > MAX_FILES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=f"Attach up to {MAX_FILES} files at a time."
        )
    checked: list[tuple[str, str, bytes]] = []
    total = 0
    for upload in files:
        name = one_line(upload.filename or "", 200) or "file"
        kind = SENDABLE.get(PurePosixPath(name).suffix.lower())
        if not kind:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"“{name}” can't be attached. Use a photo, PDF, Word, Excel, CSV or text file.",
            )
        data = upload.file.read(MAX_FILES_BYTES + 1)
        total += len(data)
        if total > MAX_FILES_BYTES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Those files are too large. Keep them under {MAX_FILES_BYTES // (1024 * 1024)}MB together.",
            )
        if not data or not _looks_like(kind, data):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=f"“{name}” is empty or damaged. Try another file."
            )
        checked.append((name, kind, data))
    return [
        SupportEmailAttachment(
            position=position,
            filename=name,
            content_type=kind,
            size=len(data),
            storage_key=asyncio.run(store_private_file(data, private_filename(name), kind, ATTACHMENT_FOLDER)),
        )
        for position, (name, kind, data) in enumerate(checked)
    ]


_SIGNATURES = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
    "application/pdf": (b"%PDF",),
}


def _looks_like(kind: str, data: bytes) -> bool:
    signatures = _SIGNATURES.get(kind)
    return signatures is None or data.startswith(signatures)


# --- Saved replies -----------------------------------------------------------


def list_saved_replies(db: Session) -> list[SupportSavedReply]:
    return list(db.scalars(select(SupportSavedReply).order_by(func.lower(SupportSavedReply.title))))


def save_reply(
    db: Session, user: User, payload: SupportSavedReplyWrite, reply_id: uuid.UUID | None = None
) -> SupportSavedReply:
    saved = _saved_reply(db, reply_id) if reply_id else SupportSavedReply()
    saved.title, saved.body = one_line(payload.title, 80), clean(payload.body)
    db.add(saved)
    db.flush()
    _audit_saved_reply(db, user, saved, "support_reply.change" if reply_id else "support_reply.add")
    db.commit()
    return saved


def delete_saved_reply(db: Session, user: User, reply_id: uuid.UUID) -> None:
    saved = _saved_reply(db, reply_id)
    _audit_saved_reply(db, user, saved, "support_reply.delete")
    db.delete(saved)
    db.commit()


def _saved_reply(db: Session, reply_id: uuid.UUID) -> SupportSavedReply:
    saved = db.get(SupportSavedReply, reply_id)
    if not saved:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That saved reply was not found.")
    return saved


def _audit_saved_reply(db: Session, user: User, saved: SupportSavedReply, action: str) -> None:
    record_admin_event(
        db, admin_user=user, event_type="support", action=action, entity_type="support_saved_reply",
        entity_id=str(saved.id), metadata={"title": saved.title}, commit=False,
    )


# --- Keeping the queue in order ----------------------------------------------


def set_status(db: Session, user: User, thread_id: uuid.UUID, new_status: str) -> SupportEmailDetailRead:
    thread = _load(db, thread_id, lock=True)
    if thread.status != new_status:
        now = datetime.now(UTC)
        thread.status = new_status
        resolved = new_status == RESOLVED
        thread.resolved_at = now if resolved else None
        thread.waiting_since = None if resolved else now
        if resolved:
            thread.unread_count = 0
        else:
            give_to_someone(db, thread, now)
        _audit(db, user, thread, "support_email.resolve" if resolved else "support_email.reopen")
        db.commit()
        announce(db, thread)
    return _detail(db, user, _load(db, thread_id))


def assign(db: Session, user: User, thread_id: uuid.UUID, admin_user_id: uuid.UUID) -> SupportEmailDetailRead:
    colleague = colleague_to_assign(db, user, admin_user_id)
    thread = _load(db, thread_id, lock=True)
    if thread.assigned_admin_user_id != colleague.id:
        thread.assigned_admin = colleague
        thread.assigned_admin_at = datetime.now(UTC)
        _audit(db, user, thread, "support_email.assign", assigned_to=str(colleague.id))
        db.commit()
        announce(db, thread)
    return _detail(db, user, _load(db, thread_id))


def set_spam(db: Session, user: User, thread_id: uuid.UUID, spam: bool) -> SupportEmailDetailRead:
    thread = _load(db, thread_id, lock=True)
    if spam:
        thread.set_aside, thread.waiting_since, thread.unread_count = SPAM, None, 0
    elif thread.set_aside:
        return_to_queue(db, thread, datetime.now(UTC))
    _audit(db, user, thread, "support_email.spam" if spam else "support_email.not_spam")
    db.commit()
    announce(db, thread)
    return _detail(db, user, _load(db, thread_id))


def announce(db: Session, thread: SupportEmailThread) -> None:
    realtime_manager.publish_many_user_event_sync(
        [str(admin.id) for admin in desk_admins(db)],
        "support.email.updated",
        _thread_read(thread).model_dump(mode="json"),
    )


# --- Helpers -----------------------------------------------------------------


def _load(db: Session, thread_id: uuid.UUID, *, lock: bool = False) -> SupportEmailThread:
    query = select(SupportEmailThread).where(SupportEmailThread.id == thread_id)
    thread = db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)
    if not thread:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="That conversation was not found.")
    return thread


def _refuse_if_out_of_date(db: Session, thread: SupportEmailThread, seen_count: int) -> None:
    """Two people must not answer the same email, nor anyone answer without all of it in view.

    Counted rather than compared by time: an email can be read here after a reply
    that was sent later than it.
    """
    if thread.message_count != seen_count:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Something new was added to this conversation. Read it, then send your reply.",
        )


def _already_sent(db: Session, client_key: str, thread_id: uuid.UUID, words: str, files: list[str]) -> bool:
    earlier = db.scalar(select(SupportEmailMessage).where(SupportEmailMessage.client_key == client_key))
    if not earlier:
        return False
    if (earlier.thread_id, earlier.body, [file.filename for file in earlier.attachments]) != (thread_id, words, files):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Your first version of this reply already went through. Read it before you send another.",
        )
    return True


def _delivery_of(message: SupportEmailMessage) -> str | None:
    if message.delivery == SENDING and datetime.now(UTC) - message.sent_at > SENDING_TIMEOUT:
        return UNCONFIRMED
    return message.delivery


def _seconds(value: object) -> int | None:
    return None if value is None else int(value)


def _audit(db: Session, user: User, thread: SupportEmailThread, action: str, **details: str) -> None:
    record_admin_event(
        db, admin_user=user, event_type="support", action=action, entity_type=ENTITY, entity_id=str(thread.id),
        metadata=details or None, commit=False,
    )


def _thread_read(thread: SupportEmailThread) -> SupportEmailThreadRead:
    return SupportEmailThreadRead(
        id=thread.id,
        subject=thread.subject,
        customer_email=thread.customer_email,
        customer_name=thread.customer_name,
        customer_user_id=thread.customer_user_id,
        status=thread.status,
        set_aside=thread.set_aside,
        assigned_admin_user_id=thread.assigned_admin_user_id,
        assigned_admin_name=thread.assigned_admin.full_name if thread.assigned_admin else None,
        waiting_since=thread.waiting_since,
        resolved_at=thread.resolved_at,
        unread_count=thread.unread_count,
        message_count=thread.message_count,
        last_message_text=thread.last_message_text,
        last_message_at=thread.last_message_at,
        created_at=thread.created_at,
    )


def _message_read(message: SupportEmailMessage) -> SupportEmailMessageRead:
    delivery = _delivery_of(message)
    return SupportEmailMessageRead(
        id=message.id,
        direction=message.direction,
        from_name=message.from_name,
        from_email=message.from_email,
        reply_to=message.reply_to,
        copied_to=message.copied_to,
        body=message.body,
        quoted=message.quoted,
        sender_confirmed=message.sender_confirmed,
        author_user_id=message.author_user_id,
        author_name=message.author.full_name if message.author else None,
        delivery=delivery,
        delivery_problem=message.delivery_problem
        or ("Sending was interrupted, so the customer may or may not have it." if delivery == UNCONFIRMED else None),
        answered_after_seconds=message.answered_after_seconds,
        attachments=[
            SupportEmailAttachmentRead(
                id=file.id,
                filename=file.filename,
                content_type=file.content_type,
                size=file.size,
                available=bool(file.storage_key),
            )
            for file in message.attachments
        ],
        sent_at=message.sent_at,
    )


def _detail(db: Session, user: User, thread: SupportEmailThread) -> SupportEmailDetailRead:
    messages = db.scalars(
        select(SupportEmailMessage)
        .where(SupportEmailMessage.thread_id == thread.id)
        .options(selectinload(SupportEmailMessage.attachments), selectinload(SupportEmailMessage.author))
        .order_by(SupportEmailMessage.sent_at, SupportEmailMessage.created_at)
        .execution_options(populate_existing=True)
    ).all()
    earlier = db.scalars(
        select(SupportEmailThread)
        .where(SupportEmailThread.customer_email == thread.customer_email, SupportEmailThread.id != thread.id, SupportEmailThread.customer_email != "")
        .order_by(SupportEmailThread.last_message_at.desc())
        .limit(5)
    ).all()
    return SupportEmailDetailRead(
        thread=_thread_read(thread),
        messages=[_message_read(message) for message in messages],
        customer=_customer(db, user, thread),
        earlier=[
            SupportEmailEarlierRead(id=t.id, subject=t.subject, status=t.status, last_message_at=t.last_message_at)
            for t in earlier
        ],
        history=_history(db, thread),
    )


def _customer(db: Session, user: User, thread: SupportEmailThread) -> SupportCustomerRead | None:
    # Looked up again each time: somebody who wrote first and joined ODOS later is found.
    account = thread.customer or find_account(db, thread.customer_email)
    if not account or account.deleted_at:
        return None
    customer = SupportCustomerRead(user_id=account.id, name=account.full_name, joined_at=account.created_at)
    if has_permission(db, user, "orders.view"):
        orders = select(Order).where(Order.user_id == account.id)
        customer.order_count = db.scalar(select(func.count()).select_from(orders.subquery())) or 0
        customer.orders = [
            SupportCustomerOrderRead.model_validate(order, from_attributes=True)
            for order in db.scalars(orders.order_by(Order.created_at.desc()).limit(5)).all()
        ]
    return customer


def _history(db: Session, thread: SupportEmailThread) -> list[SupportEmailHistoryRead]:
    """Who passed it on, closed it or reopened it. Replies are in the conversation itself."""
    events = db.scalars(
        select(SystemEventLog)
        .where(
            SystemEventLog.entity_type == ENTITY,
            SystemEventLog.entity_id == str(thread.id),
            SystemEventLog.action != "support_email.reply",
        )
        .order_by(SystemEventLog.created_at.desc())
        .limit(20)
    ).all()
    ids = {event.actor_id for event in events} | {(event.metadata_json or {}).get("assigned_to") for event in events}
    people = {str(uid): name for uid, name in db.execute(
        select(User.id, User.full_name).where(User.id.in_([i for i in ids if i]))
    ).all()} if events else {}
    return [
        SupportEmailHistoryRead(
            action=event.action.removeprefix("support_email."),
            by=people.get(event.actor_id or "", "Someone"),
            to=people.get((event.metadata_json or {}).get("assigned_to") or ""),
            at=event.created_at,
        )
        for event in events
    ]
