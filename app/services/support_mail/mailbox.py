"""Reads the support Gmail into the support desk.

Gmail stays the master copy. The mailbox is opened read-only, so nothing here can
move, delete or mark an email as read, and if this stops, every email is still
in Gmail and is picked up from where it left off.
"""

from __future__ import annotations

import imaplib
import logging
import re
import ssl
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal
from app.models.support_email import SupportEmailThread, SupportMailboxFolder
from app.services.email_design import support_email
from app.services.support_mail.intake import discard_files, is_stored, keep_files, our_addresses, store_email
from app.services.support_mail.parsing import addressed_to, parse_email, sent_by

logger = logging.getLogger(__name__)

#: Gmail's folders by the role it gives them; their names change with the language.
#: "All mail" holds what came in and what was answered from Gmail itself.
FOLDERS = {"all": rb"\All", "spam": rb"\Junk"}
TIMEOUT_SECONDS = 30
#: One run stops here and the next carries on, so a flood can't hold the job.
EMAILS_PER_RUN = 50
#: How far back the first run looks, and how far before the last good run if Gmail renumbers.
LOOK_BACK = timedelta(days=7)
#: After this many failures an email is listed by its headers alone, so it is
#: seen by a person and does not hold up everyone who wrote after it.
TRIES = 5
UNREADABLE = "This email couldn't be opened here. Read it in the support Gmail."
_LOCK = 7_216_401_133

_LISTED = re.compile(rb'\((?P<flags>[^)]*)\) (?:"[^"]*"|NIL) (?P<name>.+)$')


class MailboxProblem(Exception):
    """Something a person has to know about, in words they can act on."""


def read_support_mailbox() -> None:
    if not settings.support_mailbox_is_configured:
        return
    with SessionLocal() as guard:
        # Every API worker runs this timer. Held until `guard` closes.
        if not guard.scalar(select(func.pg_try_advisory_xact_lock(_LOCK))):
            return
        with SessionLocal() as db:
            try:
                connection = _sign_in()
                try:
                    for name, mailbox in _find_folders(connection).items():
                        _read_folder(db, connection, name, mailbox)
                finally:
                    with suppress(Exception):
                        connection.logout()
            except MailboxProblem as problem:
                db.rollback()
                _note_problem(db, str(problem))
            except (OSError, imaplib.IMAP4.error) as exc:
                db.rollback()
                logger.warning("The support mailbox could not be read (%s)", type(exc).__name__)
                _note_problem(db, "Gmail isn't answering.")


def _sign_in() -> imaplib.IMAP4_SSL:
    # Left to itself imaplib accepts any certificate, and a password follows.
    connection = imaplib.IMAP4_SSL(
        settings.support_mailbox_host.strip(), ssl_context=ssl.create_default_context(), timeout=TIMEOUT_SECONDS
    )
    try:
        # Google shows an app password in groups of four; the spaces are not part of it.
        connection.login(settings.support_mailbox_user.strip(), "".join(settings.support_mailbox_password.split()))
    except (TimeoutError, imaplib.IMAP4.abort):
        raise
    except imaplib.IMAP4.error as exc:
        with suppress(Exception):
            connection.shutdown()
        raise MailboxProblem("Gmail refused the sign-in. The app password may have been removed.") from exc
    return connection


def _find_folders(connection: imaplib.IMAP4) -> dict[str, bytes]:
    _, listed = connection.list()
    found: dict[str, bytes] = {}
    for line in listed or []:
        match = _LISTED.search(line) if isinstance(line, bytes) else None
        if not match:
            continue
        for name, flag in FOLDERS.items():
            if flag in match["flags"].split():
                found[name] = match["name"]
    if "all" not in found:
        raise MailboxProblem('Gmail is hiding "All Mail". Turn on "Show in IMAP" for it in Gmail\'s label settings.')
    return found


def _read_folder(
    db: Session, connection: imaplib.IMAP4, name: str, mailbox: bytes
) -> None:
    ok, _ = connection.select(mailbox.decode("ascii"), readonly=True)
    if ok != "OK":
        raise MailboxProblem("Gmail wouldn't open one of its folders.")
    folder = _folder(db, name)
    validity = int((connection.response("UIDVALIDITY")[1] or [b"0"])[0] or 0)
    if validity and folder.uid_validity != validity:
        # The numbers were reset, or this is the first run. Emails already stored are recognised.
        folder.uid_validity, folder.last_uid, folder.stuck_uid, folder.stuck_tries = validity, 0, None, 0
    last_uid, since = folder.last_uid, (folder.checked_at or datetime.now(UTC)) - LOOK_BACK
    db.commit()

    for uid in _new_emails(connection, last_uid, since)[:EMAILS_PER_RUN]:
        give_up = _has_failed_enough(folder, uid)
        db.commit()  # Gmail can be slow, and a database connection is scarce.
        thread = None
        raw, received_at = _take(connection, uid, headers_only=give_up)
        if raw is not None:
            # Counted before it is tried, so an email that kills this process is given up on too.
            folder.stuck_tries = folder.stuck_tries + 1 if folder.stuck_uid == uid else 1
            folder.stuck_uid = uid
            db.commit()
            try:
                thread = _store(db, raw, received_at, in_spam=name == "spam", headers_only=give_up)
            except Exception as exc:
                db.rollback()
                logger.exception("An email to support could not be stored")
                raise MailboxProblem("A new email couldn't be stored. It will be tried again.") from exc
        folder.last_uid, folder.stuck_uid, folder.stuck_tries = uid, None, 0
        db.commit()
        if thread is not None:
            _announce(db, thread)
    folder.checked_at, folder.problem, folder.problem_since = datetime.now(UTC), None, None
    db.commit()


def _has_failed_enough(folder: SupportMailboxFolder, uid: int) -> bool:
    return folder.stuck_uid == uid and folder.stuck_tries >= TRIES


def _new_emails(connection: imaplib.IMAP4, last_uid: int, since: datetime) -> list[int]:
    if last_uid:
        criteria = f"UID {last_uid + 1}:*"
    else:
        month = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][since.month - 1]
        criteria = f"SINCE {since.day:02d}-{month}-{since.year}"
    ok, found = connection.uid("SEARCH", None, criteria)
    if ok != "OK":
        raise MailboxProblem("Gmail wouldn't list the new emails.")
    numbers = sorted(int(number) for number in (found[0] or b"").split())
    # "5:*" answers with the newest email even when that is number 4.
    return [number for number in numbers if number > last_uid]


def _take(connection: imaplib.IMAP4, uid: int, *, headers_only: bool) -> tuple[bytes | None, datetime]:
    """An email written to support. None for anybody else's, which is left unopened:
    everything sent to any @odos.market address lands in this Gmail, and so does Google's own mail."""
    headers, received_at = _fetch(connection, uid, "BODY.PEEK[HEADER]")
    if headers is None:
        return None, received_at
    if support_email().lower() not in addressed_to(headers) and sent_by(headers) not in our_addresses():
        return None, received_at
    return (headers, received_at) if headers_only else _fetch(connection, uid, "BODY.PEEK[]")


def _store(
    db: Session, raw: bytes, received_at: datetime, *, in_spam: bool, headers_only: bool
) -> SupportEmailThread | None:
    mail = parse_email(raw, with_content=not headers_only)
    if headers_only:
        mail.body = UNREADABLE
    is_new = not is_stored(db, mail.message_id)
    db.commit()
    thread = None
    try:
        if is_new:
            keep_files(mail)
        thread = store_email(db, mail, received_at=received_at, in_spam=in_spam)
        return thread
    finally:
        if thread is None:
            discard_files(mail)


def _fetch(connection: imaplib.IMAP4, uid: int, part: str) -> tuple[bytes | None, datetime]:
    ok, answer = connection.uid("FETCH", str(uid), f"(INTERNALDATE {part})")
    if ok != "OK":
        raise MailboxProblem("Gmail wouldn't hand over a new email.")
    for piece in answer or []:
        if isinstance(piece, tuple):
            # When it arrived, by Gmail's clock. The Date inside an email is whatever its sender wrote.
            arrived = re.search(rb'INTERNALDATE "([^"]+)"', b" ".join(p for p in answer if isinstance(p, bytes)) + piece[0])
            when = datetime.strptime(arrived.group(1).decode().strip(), "%d-%b-%Y %H:%M:%S %z") if arrived else None
            return piece[1], (when or datetime.now(UTC)).astimezone(UTC)
    return None, datetime.now(UTC)  # deleted from Gmail since it was listed


def _folder(db: Session, name: str) -> SupportMailboxFolder:
    folder = db.get(SupportMailboxFolder, name)
    if folder is None:
        folder = SupportMailboxFolder(name=name, last_uid=0, stuck_tries=0)
        db.add(folder)
        db.flush()
    return folder


def _note_problem(db: Session, problem: str) -> None:
    folder = _folder(db, "all")
    if folder.problem != problem:
        folder.problem = problem
        folder.problem_since = folder.problem_since or datetime.now(UTC)
    db.commit()


def _announce(db: Session, thread: SupportEmailThread) -> None:
    from app.controllers.support_email_controller import announce

    with suppress(Exception):
        announce(db, thread)
