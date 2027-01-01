"""Reading the support Gmail: nothing missed, nothing twice, and never silent when it stops."""

from __future__ import annotations

import imaplib
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.controllers import support_email_controller as ctl
from app.core.celery_app import celery_app
from app.core.config import settings
from app.core.database import engine
from app.models.support_email import SupportEmailMessage, SupportMailboxFolder
from app.services.support_mail import mailbox

ALL = b'(\\All \\HasNoChildren) "/" "[Gmail]/All Mail"'
SPAM = b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"'
INBOX = b'(\\HasNoChildren) "/" "INBOX"'


def _email(n, to="support@odos.market", sender="ama@example.com", body="Hello"):
    return (
        f"Delivered-To: odos.support@gmail.com\r\nDelivered-To: {to}\r\nFrom: Ama <{sender}>\r\nTo: {to}\r\n"
        f"Subject: Question {n}\r\nMessage-ID: <m{n}@example.com>\r\n\r\n{body} {n}\r\n"
    ).encode()


class FakeGmail:
    """Answers in the shapes imaplib gives for Gmail, and refuses anything that would change the mailbox."""

    def __init__(self):
        self.folders = {"[Gmail]/All Mail": {}, "[Gmail]/Spam": {}}
        self.listed = [INBOX, ALL, SPAM]
        self.validity = 7
        self.password = "abcdefgh"
        self.opened = []
        self.searched = []
        self.down = False

    def __call__(self, _host, ssl_context, timeout):
        assert timeout and ssl_context.verify_mode == ssl.CERT_REQUIRED and ssl_context.check_hostname
        if self.down:
            raise TimeoutError
        return self

    def login(self, _user, password):
        if password != self.password:
            raise imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] Invalid credentials")

    def list(self):
        return "OK", self.listed

    def select(self, name, readonly=False):
        assert readonly, "the mailbox must never be opened for writing"
        self.current = self.folders[name.strip('"')]
        return "OK", [b"1"]

    def response(self, _name):
        return "UIDVALIDITY", [str(self.validity).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            self.searched.append(args[1])
            uids = sorted(self.current)
            if args[1].startswith("UID "):
                first = int(args[1][4:].split(":")[0])
                uids = [u for u in uids if u >= first] or uids[-1:]
            return "OK", [" ".join(map(str, uids)).encode()]
        assert command == "FETCH" and "PEEK" in args[1], "reading must not mark the email as read"
        uid = int(args[0])
        raw = self.current.get(uid)
        if raw is None:
            return "OK", [None]
        if "HEADER" in args[1]:
            raw = raw.split(b"\r\n\r\n")[0] + b"\r\n\r\n"
        else:
            self.opened.append(uid)
        head = b'1 (UID %d INTERNALDATE "01-Jan-2027 15:32:36 +0000" BODY[] {%d}' % (uid, len(raw))
        return "OK", [(head, raw), b")"]

    def shutdown(self):
        pass

    def logout(self):
        pass


@pytest.fixture
def db():
    with engine.connect() as connection:
        outer = connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as session:
            yield session
        outer.rollback()


class _Borrowed:
    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *_exc):
        return False


@pytest.fixture
def gmail(db, monkeypatch):
    fake = FakeGmail()
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", fake)
    monkeypatch.setattr(mailbox, "SessionLocal", lambda: _Borrowed(db))
    monkeypatch.setattr(settings, "support_mailbox_user", "odos.support@gmail.com")
    monkeypatch.setattr(settings, "support_mailbox_password", "abcd efgh")
    return fake


@pytest.fixture
def inbox(gmail):
    return gmail.folders["[Gmail]/All Mail"]


def _stored(db):
    found = select(SupportEmailMessage.message_id).where(SupportEmailMessage.message_id.like("<m%@example.com>"))
    return sorted(db.scalars(found.order_by(SupportEmailMessage.message_id)))


def test_new_email_arrives_once_with_gmails_own_time(db, gmail, inbox):
    inbox.update({3: _email(1), 9: _email(2)})
    mailbox.read_support_mailbox()
    mailbox.read_support_mailbox()
    assert _stored(db) == ["<m1@example.com>", "<m2@example.com>"]
    assert gmail.opened == [3, 9]
    first = db.scalar(select(SupportEmailMessage).where(SupportEmailMessage.message_id == "<m1@example.com>"))
    assert (first.sent_at, first.body) == (datetime(2027, 1, 1, 15, 32, 36, tzinfo=UTC), "Hello 1")
    inbox[12] = _email(3)
    mailbox.read_support_mailbox()
    assert len(_stored(db)) == 3


def test_email_for_other_addresses_is_never_opened(db, gmail, inbox):
    inbox.update({1: _email(1, to="info@odos.market"), 2: _email(2, to="odos.support@gmail.com", sender="a@google.com")})
    mailbox.read_support_mailbox()
    assert gmail.opened == [] and _stored(db) == []


def test_spam_is_brought_in_and_set_aside(db, gmail):
    gmail.folders["[Gmail]/Spam"][1] = _email(1)
    mailbox.read_support_mailbox()
    message = db.scalar(select(SupportEmailMessage).where(SupportEmailMessage.message_id == "<m1@example.com>"))
    assert message.thread.set_aside == "spam"


def test_gmail_renumbering_the_mailbox_repeats_and_loses_nothing(db, gmail, inbox):
    inbox[90] = _email(1)
    mailbox.read_support_mailbox()
    gmail.validity = 8
    inbox.clear()
    inbox.update({1: _email(1), 2: _email(2)})
    mailbox.read_support_mailbox()
    assert _stored(db) == ["<m1@example.com>", "<m2@example.com>"]


def test_a_renumbering_followed_by_a_bad_email_loses_nothing(db, gmail, inbox, monkeypatch):
    inbox[90] = _email(1)
    mailbox.read_support_mailbox()
    gmail.validity = 8
    inbox.clear()
    inbox.update({1: _email(2), 2: _email(3)})
    monkeypatch.setattr(mailbox, "store_email", lambda *a, **k: (_ for _ in ()).throw(ValueError()))
    mailbox.read_support_mailbox()
    monkeypatch.undo()
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", gmail)
    monkeypatch.setattr(mailbox, "SessionLocal", lambda: _Borrowed(db))
    monkeypatch.setattr(settings, "support_mailbox_user", "odos.support@gmail.com")
    monkeypatch.setattr(settings, "support_mailbox_password", "abcd efgh")
    mailbox.read_support_mailbox()
    assert _stored(db) == ["<m1@example.com>", "<m2@example.com>", "<m3@example.com>"]


def test_after_a_long_silence_a_renumbered_mailbox_is_read_from_where_it_stopped(db, gmail):
    mailbox.read_support_mailbox()
    stopped = datetime.now(UTC) - timedelta(days=40)
    db.get(SupportMailboxFolder, "all").checked_at = stopped
    db.flush()
    gmail.validity = 8
    mailbox.read_support_mailbox()
    assert gmail.searched[-2] == f"SINCE {(stopped - mailbox.LOOK_BACK):%d-%b-%Y}"


def test_an_email_that_kills_the_process_is_given_up_on(db, inbox, monkeypatch):
    real = mailbox.parse_email

    def parse(raw, **options):
        if options.get("with_content", True):
            raise SystemExit
        return real(raw, **options)

    monkeypatch.setattr(mailbox, "parse_email", parse)
    inbox[1] = _email(1)
    for _ in range(mailbox.TRIES):
        with pytest.raises(SystemExit):
            mailbox.read_support_mailbox()
    mailbox.read_support_mailbox()
    assert _stored(db) == ["<m1@example.com>"]


def test_gmail_being_down_is_not_held_against_an_email(db, gmail, inbox, monkeypatch):
    inbox[1] = _email(1)
    monkeypatch.setattr(mailbox, "_fetch", lambda *a: (_ for _ in ()).throw(TimeoutError()))
    for _ in range(mailbox.TRIES + 1):
        mailbox.read_support_mailbox()
    assert db.get(SupportMailboxFolder, "all").stuck_tries == 0


def test_files_of_an_email_that_was_not_stored_are_thrown_away(db, inbox, monkeypatch):
    thrown = []
    monkeypatch.setattr(mailbox, "keep_files", lambda mail: None)
    monkeypatch.setattr(mailbox, "discard_files", lambda mail: thrown.append(mail.message_id))
    monkeypatch.setattr(mailbox, "store_email", lambda *a, **k: (_ for _ in ()).throw(ValueError()))
    inbox[1] = _email(1)
    mailbox.read_support_mailbox()
    assert thrown == ["<m1@example.com>"]


def test_a_flood_is_taken_in_turns(db, inbox, monkeypatch):
    monkeypatch.setattr(mailbox, "EMAILS_PER_RUN", 2)
    inbox.update({n: _email(n) for n in range(1, 6)})
    for expected in (2, 4, 5):
        mailbox.read_support_mailbox()
        assert len(_stored(db)) == expected


def test_one_bad_email_is_retried_then_listed_and_never_blocks_the_rest(db, inbox, monkeypatch):
    real = mailbox.parse_email

    def parse(raw, **options):
        if b"Question 1\r\n" in raw and options.get("with_content", True):
            raise ValueError("unreadable")
        return real(raw, **options)

    monkeypatch.setattr(mailbox, "parse_email", parse)
    inbox.update({1: _email(1), 2: _email(2)})
    for _ in range(mailbox.TRIES):
        mailbox.read_support_mailbox()
        assert _stored(db) == []
        assert "couldn't be stored" in ctl.desk(db).mailbox.problem
    mailbox.read_support_mailbox()
    assert _stored(db) == ["<m1@example.com>", "<m2@example.com>"]
    bad = db.scalar(select(SupportEmailMessage).where(SupportEmailMessage.message_id == "<m1@example.com>"))
    assert bad.body == mailbox.UNREADABLE and bad.from_email == "ama@example.com"
    assert ctl.desk(db).mailbox.problem is None


@pytest.mark.parametrize("broken, says", [("password", "refused the sign-in"), ("down", "isn't answering"), ("hidden", "All Mail")])
def test_when_it_stops_the_desk_is_told_and_it_recovers_by_itself(db, gmail, inbox, broken, says):
    inbox[1] = _email(1)
    if broken == "password":
        gmail.password = "changed"
    elif broken == "down":
        gmail.down = True
    else:
        gmail.listed = [INBOX]
    mailbox.read_support_mailbox()
    told = ctl.desk(db).mailbox
    assert says in told.problem and told.problem_since
    mailbox.read_support_mailbox()
    assert ctl.desk(db).mailbox.problem_since == told.problem_since, "it has been broken since the first failure"
    gmail.password, gmail.down, gmail.listed = "abcdefgh", False, [INBOX, ALL, SPAM]
    mailbox.read_support_mailbox()
    assert ctl.desk(db).mailbox.problem is None
    assert _stored(db) == ["<m1@example.com>"]


def test_a_reader_that_quietly_died_is_noticed(db, gmail):
    mailbox.read_support_mailbox()
    db.get(SupportMailboxFolder, "all").checked_at = datetime.now(UTC) - timedelta(minutes=30)
    db.flush()
    assert "stopped arriving" in ctl.desk(db).mailbox.problem


def test_without_settings_gmail_is_never_contacted(monkeypatch):
    monkeypatch.setattr(settings, "support_mailbox_password", "")
    monkeypatch.setattr(mailbox.imaplib, "IMAP4_SSL", lambda *a, **k: pytest.fail("contacted Gmail"))
    mailbox.read_support_mailbox()


def test_both_ways_of_running_timers_read_the_mailbox():
    assert "support-mailbox" in celery_app.conf.beat_schedule
    assert "asyncio.create_task(_support_mailbox_loop())" in Path("app/main.py").read_text()
