"""Email to support: into the right conversation, to one person, and answered once."""

from __future__ import annotations

import io
import re
import smtplib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import requests
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.controllers import support_email_controller as ctl
from app.controllers.chat_controller import assign_support_thread, list_chat_threads
from app.core.auth import get_current_user
from app.core.config import settings
from app.core.database import engine, get_db
from app.main import app
from app.models import ChatThread, Order, Store, User
from app.models.chat import ChatThreadType, SupportChatStatus
from app.models.support_email import SupportEmailMessage, SupportEmailThread
from app.services.account_deletion_service import delete_account
from app.services.support_desk import admin_for_new_thread, count_waiting
from app.services.support_mail import intake, sending
from app.services.support_mail.parsing import IncomingAttachment, IncomingEmail

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 50


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(settings, "support_mailbox_user", "odos.support@gmail.com")
    with engine.connect() as connection:
        outer = connection.begin()
        with Session(connection, join_transaction_mode="create_savepoint") as session:
            yield session
        outer.rollback()


@pytest.fixture
def storage(monkeypatch):
    kept: dict[str, tuple[bytes, str]] = {}

    async def store(data, filename, kind, folder):
        key = f"s3:{folder}/{len(kept)}/{filename}"
        kept[key] = (data, kind)
        return key

    async def fetch(key):
        return kept[key]

    monkeypatch.setattr(intake, "store_private_file", store)
    monkeypatch.setattr(ctl, "store_private_file", store)
    monkeypatch.setattr(ctl, "fetch_private_document", fetch)
    return kept


@pytest.fixture
def sent(monkeypatch):
    """Everything handed to the mail service."""
    box: list[sending.OutgoingEmail] = []

    def send(mail):
        box.append(mail)
        return mail.message_id

    monkeypatch.setattr(sending, "send", send)
    return box


def _person(db, name="Ama Mensah", email=None, **extra):
    user = User(full_name=name, email=email or f"{uuid.uuid4().hex}@example.com", is_verified=True, **extra)
    db.add(user)
    db.flush()
    return user


def _admin(db, band="support", name="Esi Boateng"):
    return _person(db, name, role="admin", admin_permission=band)


def _mail(body="Where is it?", *, sender="ama@example.com", subject="Where is my order", **extra):
    values = {
        "message_id": f"<{uuid.uuid4().hex}@mail.example.com>", "from_email": sender, "from_name": "Ama Mensah",
        "subject": subject, "body": body, "quoted": "", "recipients": ["support@odos.market"],
    }
    return IncomingEmail(**{**values, **extra})


def _arrive(db, mail=None, at=NOW, **extra):
    mail = mail or _mail()
    intake.keep_files(mail)
    thread = intake.store_email(db, mail, received_at=at, **extra)
    db.flush()
    return thread


def _reply(db, admin, thread, body="It is on its way.", *, key=None, seen=None, files=()):
    seen = thread.message_count if seen is None else seen
    return ctl.reply(
        db, admin, thread.id, body=body, client_key=key or uuid.uuid4().hex, seen_count=seen,
        files=[UploadFile(io.BytesIO(data), filename=name) for name, data in files],
    )


def _refused(call, *args, **kwargs):
    with pytest.raises(HTTPException) as refusal:
        call(*args, **kwargs)
    return refusal.value.status_code


# --- Arriving ----------------------------------------------------------------


def test_an_email_waits_on_the_desk_with_one_named_person(db):
    person = _admin(db)
    db.query(User).filter(User.role == "admin", User.id != person.id).update({"is_active": False})
    before = count_waiting(db)
    thread = _arrive(db)
    assert (thread.status, thread.waiting_since, thread.unread_count) == ("waiting_on_admin", NOW, 1)
    assert thread.assigned_admin_user_id == person.id
    assert count_waiting(db) == before + 1
    assert thread.id in {t.id for t in ctl.list_threads(db)}


def test_reading_the_mailbox_twice_stores_an_email_once(db):
    mail = _mail()
    assert _arrive(db, mail) is not None
    assert _arrive(db, mail) is None


def test_an_answer_joins_its_conversation_even_with_another_subject_or_address(db):
    first = _mail()
    thread = _arrive(db, first)
    again = _arrive(db, _mail(subject="Hi", sender="ama.work@example.com", references=[first.message_id]))
    assert again.id == thread.id


def test_the_same_subject_joins_only_for_the_same_person_and_only_while_recent(db):
    thread = _arrive(db)
    assert _arrive(db, _mail(subject="Re: where is my order")).id == thread.id
    assert _arrive(db, _mail(sender="kofi@example.com")).id != thread.id
    assert _arrive(db, at=NOW + timedelta(days=45)).id != thread.id


def test_writing_again_reopens_it_and_the_wait_counts_from_the_first_email(db):
    thread = _arrive(db)
    _arrive(db, at=NOW + timedelta(hours=2))
    assert (thread.waiting_since, thread.unread_count) == (NOW, 2)
    ctl.set_status(db, _admin(db), thread.id, "resolved")
    assert thread.waiting_since is None
    later = NOW + timedelta(days=1)
    _arrive(db, at=later)
    assert (thread.status, thread.waiting_since, thread.resolved_at) == ("waiting_on_admin", later, None)


@pytest.mark.parametrize("extra", [{"automatic": True}, {}])
def test_spam_and_newsletters_are_listed_but_nobody_is_waiting(db, extra):
    before = count_waiting(db)
    thread = _arrive(db, _mail(**extra), in_spam=not extra)
    assert thread.set_aside == ("automatic" if extra else "spam")
    assert (thread.assigned_admin_user_id, thread.waiting_since) == (None, None)
    assert count_waiting(db) == before
    assert thread.id in {t.id for t in ctl.list_threads(db)}


def test_an_out_of_office_note_does_not_put_an_answered_customer_back_in_the_queue(db, sent):
    thread = _arrive(db)
    _reply(db, _admin(db), thread)
    _arrive(db, _mail("I am away", automatic=True))
    assert (thread.status, thread.set_aside) == ("waiting_on_customer", None)


def test_not_spam_works_from_gmail_and_from_the_admin(db):
    mail = _mail()
    thread = _arrive(db, mail, in_spam=True)
    assert _arrive(db, mail).id == thread.id
    assert (thread.set_aside, thread.waiting_since) == (None, NOW)
    admin = _admin(db)
    ctl.set_spam(db, admin, thread.id, True)
    assert thread.set_aside == "spam"
    ctl.set_spam(db, admin, thread.id, False)
    assert thread.set_aside is None and thread.assigned_admin_user_id


def test_an_answer_typed_in_gmail_counts_as_answered(db):
    first = _mail()
    thread = _arrive(db, first)
    from_gmail = _mail(
        "It is coming", sender="support@odos.market", recipients=["ama@example.com"], references=[first.message_id]
    )
    _arrive(db, from_gmail, at=NOW + timedelta(minutes=12))
    assert (thread.status, thread.waiting_since, thread.unread_count) == ("waiting_on_customer", None, 0)
    last = ctl._detail(db, _admin(db), thread).messages[-1]
    assert (last.direction, last.author_name, last.answered_after_seconds) == ("out", None, 720)


def test_a_stranger_using_our_address_cannot_answer_for_us(db):
    first = _mail()
    thread = _arrive(db, first)
    forged = {"sender": "support@odos.market", "recipients": ["support@odos.market", "ama@example.com"],
              "references": [first.message_id]}
    _arrive(db, _mail("Pay here", **forged, sender_confirmed=False))
    assert thread.status == "waiting_on_admin"
    assert ctl._detail(db, _admin(db), thread).messages[-1].direction == "in"
    assert _arrive(db, _mail("Our own copy", **forged, sender_confirmed=True)) is None


def test_mail_we_start_ourselves_is_not_a_support_request(db):
    assert _arrive(db, _mail(sender="support@odos.market", recipients=["bank@example.com"])) is None
    assert _arrive(db, _mail(sender="odos.support@gmail.com")) is None


def test_files_are_kept_privately_and_a_failure_loses_nothing(db, storage, monkeypatch):
    files = [IncomingAttachment("photo.png", "image/png", PNG),
             IncomingAttachment("huge.mov", "video/quicktime", b"x" * (intake.MAX_ATTACHMENT_BYTES + 1))]
    thread = _arrive(db, _mail("", attachments=files))
    kept, huge = ctl._detail(db, _admin(db), thread).messages[0].attachments
    assert (kept.available, huge.available) == (True, False)
    assert thread.last_message_text == "Sent a file"
    assert ctl.read_attachment(db, kept.id) == (PNG, "image/png", "photo.png", True)
    assert _refused(ctl.read_attachment, db, huge.id) == 404

    async def down(*_args):
        raise HTTPException(status_code=502)

    monkeypatch.setattr(intake, "store_private_file", down)
    thread = _arrive(db, _mail(sender="b@example.com", attachments=[IncomingAttachment("photo.png", "image/png", PNG)]))
    assert ctl._detail(db, _admin(db), thread).messages[0].attachments[0].available is False


@pytest.mark.parametrize("kind, data", [("text/html", b"<script>"), ("image/svg+xml", b"<svg>"), ("image/png", b"<html>")])
def test_a_strangers_file_never_opens_inside_the_admin(db, storage, kind, data):
    thread = _arrive(db, _mail(attachments=[IncomingAttachment("x", kind, data)]))
    file = ctl._detail(db, _admin(db), thread).messages[0].attachments[0]
    _, served_as, _, viewable = ctl.read_attachment(db, file.id)
    assert (served_as, viewable) == ("application/octet-stream", False)


# --- Who has it --------------------------------------------------------------


def test_it_goes_to_the_support_person_before_the_owner_and_to_the_least_busy(db):
    db.query(User).filter(User.role == "admin").update({"is_active": False})
    owner = _admin(db, "super_admin")
    assert admin_for_new_thread(db).id == owner.id, "with nobody else, the owner gets it"
    first, second = _admin(db), _admin(db)
    given = [_arrive(db, _mail(sender=f"{n}@example.com")).assigned_admin_user_id for n in range(4)]
    assert sorted(given, key=str) == sorted([first.id, second.id] * 2, key=str)


def test_somebody_who_left_does_not_keep_the_conversation(db):
    db.query(User).filter(User.role == "admin").update({"is_active": False})
    gone = _admin(db)
    thread = _arrive(db)
    stays = _admin(db)
    gone.is_active = False
    _arrive(db)
    assert thread.assigned_admin_user_id == stays.id


def test_passing_it_on(db):
    manager, colleague, outsider = _admin(db, "admin", "Yaw Owusu"), _admin(db, name="Efua Sarpong"), _admin(db, "inventory")
    thread = _arrive(db)
    thread.assigned_admin_user_id = manager.id
    db.flush()
    detail = ctl.assign(db, manager, thread.id, colleague.id)
    assert detail.thread.assigned_admin_name == "Efua Sarpong"
    assert [(h.action, h.by, h.to) for h in detail.history] == [("assign", "Yaw Owusu", "Efua Sarpong")]
    assert _refused(ctl.assign, db, manager, thread.id, outsider.id) == 400
    assert _refused(ctl.assign, db, outsider, thread.id, colleague.id) == 403


def test_a_chat_can_be_passed_on_too(db):
    customer, first, second = _person(db), _admin(db), _admin(db)
    store = Store(id=f"st_{uuid.uuid4().hex[:12]}", slug=uuid.uuid4().hex, title="Desk", image_key="k.jpg")
    db.add(store)
    db.flush()
    chat = ChatThread(
        customer_user_id=customer.id, vendor_user_id=first.id, store_id=store.id, thread_type=ChatThreadType.SUPPORT,
        support_status=SupportChatStatus.WAITING_ON_ADMIN, last_message_text="Hi", last_message_at=NOW,
    )
    db.add(chat)
    db.flush()
    passed = assign_support_thread(db, _admin(db, "admin"), str(chat.id), second.id)
    assert (passed.assigned_admin_user_id, passed.support_status) == (second.id, "waiting_on_admin")
    assert str(chat.id) in {str(t.id) for t in list_chat_threads(db, second, scope="support")}
    assert _refused(assign_support_thread, db, customer, str(chat.id), second.id) == 403


# --- Answering ---------------------------------------------------------------


def test_a_reply_reaches_the_customer_inside_their_conversation(db, sent, storage):
    first = _mail(references=["<older@x>"])
    thread = _arrive(db, first, at=datetime.now(UTC) - timedelta(minutes=30))
    admin = _admin(db)
    detail = _reply(db, admin, thread, "It is coming.\n\nSee https://odos.market/orders.", files=[("map.png", PNG)])
    [mail] = sent
    assert (mail.to_email, mail.subject, mail.answers) == ("ama@example.com", "Re: Where is my order", first.message_id)
    assert mail.files == [("map.png", "image/png", PNG)]
    message = sending.as_message(mail)
    assert message["From"] == "ODOS Support <support@odos.market>"
    assert message["In-Reply-To"] == first.message_id
    assert message["References"] == f"<older@x> {first.message_id}"
    assert "Esi\nODOS Support" in mail.text and "> Where is it?" in mail.text
    assert '<a href="https://odos.market/orders">' in mail.html
    last = detail.messages[-1]
    assert (last.delivery, last.author_name) == ("sent", "Esi Boateng")
    assert 1795 <= last.answered_after_seconds <= 1810
    assert (detail.thread.status, detail.thread.unread_count) == ("waiting_on_customer", 0)


def test_the_customers_next_email_finds_the_reply(db, sent):
    thread = _arrive(db)
    _reply(db, _admin(db), thread)
    answer = _mail("Thank you", subject="Other", sender="other@example.com", references=[sent[0].message_id])
    assert _arrive(db, answer, at=datetime.now(UTC)).id == thread.id


def test_pressing_send_twice_sends_once(db, sent):
    thread, admin = _arrive(db), _admin(db)
    _reply(db, admin, thread, key="same-key-1")
    _reply(db, admin, thread, key="same-key-1")
    assert len(sent) == 1


def test_two_people_cannot_answer_the_same_email(db, sent):
    thread = _arrive(db)
    seen = thread.message_count
    _reply(db, _admin(db), thread, seen=seen)
    assert _refused(_reply, db, _admin(db), thread, seen=seen) == 409
    assert len(sent) == 1


def test_an_email_read_late_is_never_taken_for_answered(db, sent):
    """Written before our reply, but only read from Gmail after it."""
    now = datetime.now(UTC)
    thread, admin = _arrive(db, at=now - timedelta(hours=1)), _admin(db)
    _reply(db, admin, thread)
    on_screen = thread.message_count
    _arrive(db, _mail("Wait, wrong address!"), at=now - timedelta(seconds=30))
    db.commit()
    assert (thread.status, thread.unread_count) == ("waiting_on_admin", 1)
    assert _refused(_reply, db, admin, thread, seen=on_screen) == 409
    assert thread.status == "waiting_on_admin" and len(sent) == 1


def test_an_answer_from_gmail_read_late_does_not_answer_a_newer_email(db):
    first = _mail()
    thread = _arrive(db, first)
    later = NOW + timedelta(minutes=9)
    _arrive(db, _mail("And another thing"), at=later)
    from_gmail = _mail("Yes", sender="support@odos.market", recipients=["ama@example.com"], references=[first.message_id])
    _arrive(db, from_gmail, at=NOW + timedelta(minutes=5))
    assert (thread.status, thread.waiting_since, thread.unread_count) == ("waiting_on_admin", later, 1)


def test_a_changed_reply_is_not_mistaken_for_the_one_that_went(db, sent):
    thread, admin = _arrive(db), _admin(db)
    _reply(db, admin, thread, "First", key="same-key-1")
    assert _refused(_reply, db, admin, thread, "Changed", key="same-key-1") == 409
    other = _arrive(db, _mail(sender="kofi@example.com"))
    assert _refused(_reply, db, admin, other, "First", key="same-key-1") == 409
    assert len(sent) == 1


def test_sending_again_needs_the_newest_email_in_view(db, monkeypatch):
    def refuse(_mail):
        raise sending.NotSent("No.")

    monkeypatch.setattr(sending, "send", refuse)
    thread, admin = _arrive(db), _admin(db)
    failed = _reply(db, admin, thread).messages[-1]
    _arrive(db, _mail("Forget it, I found it"), at=datetime.now(UTC))
    assert _refused(ctl.send_again, db, admin, thread.id, failed.id, seen_count=2) == 409


def test_a_known_customer_in_gmails_spam_still_waits_on_us(db, sent):
    thread = _arrive(db)
    _reply(db, _admin(db), thread)
    _arrive(db, _mail("Hello?", sender_confirmed=True), at=datetime.now(UTC), in_spam=True)
    assert (thread.status, thread.set_aside) == ("waiting_on_admin", None)


def test_an_unproven_email_in_spam_waits_once_gmail_is_told_it_is_not(db, sent):
    thread = _arrive(db)
    _reply(db, _admin(db), thread)
    mail = _mail("Hello?", sender_confirmed=False)
    _arrive(db, mail, at=datetime.now(UTC), in_spam=True)
    assert (thread.status, thread.unread_count) == ("waiting_on_customer", 1)
    _arrive(db, mail)
    assert (thread.status, thread.unread_count) == ("waiting_on_admin", 1)
    assert _arrive(db, mail) is None


def test_an_email_with_no_sender_is_listed_but_cannot_be_answered(db, sent):
    thread = _arrive(db, _mail(sender="", from_name=None))
    assert thread.customer_name == "Unknown sender" and thread.status == "waiting_on_admin"
    assert _arrive(db, _mail(sender="", from_name=None)).id != thread.id, "two strangers are not one person"
    assert ctl._detail(db, _admin(db), thread).earlier == []
    assert _refused(_reply, db, _admin(db), thread) == 400


@pytest.mark.parametrize("error, state", [(sending.NotSent("No."), "failed"), (sending.MayHaveBeenSent(), "unconfirmed"),
                                          (RuntimeError("bug"), "failed")])
def test_a_reply_that_did_not_go_keeps_the_customer_waiting_and_can_go_again(db, monkeypatch, error, state):
    thread, admin = _arrive(db), _admin(db)
    box = []

    def send(mail):
        box.append(mail)
        if len(box) == 1:
            raise error
        return mail.message_id

    monkeypatch.setattr(sending, "send", send)
    detail = _reply(db, admin, thread)
    failed = detail.messages[-1]
    assert failed.delivery == state and failed.delivery_problem
    assert detail.thread.status == "waiting_on_admin"
    again = ctl.send_again(db, admin, thread.id, failed.id, seen_count=2)
    assert (again.messages[-1].delivery, again.thread.status) == ("sent", "waiting_on_customer")
    assert box[0].message_id == box[1].message_id, "the customer's inbox can spot the copy"
    ctl.send_again(db, admin, thread.id, failed.id, seen_count=2)
    assert len(box) == 2, "one that arrived is not sent again"


def test_a_reply_cut_off_half_way_is_not_left_saying_sending(db, sent):
    thread, admin = _arrive(db), _admin(db)
    _reply(db, admin, thread)
    message = db.scalars(select(SupportEmailMessage).where(SupportEmailMessage.direction == "out")).all()[-1]
    message.delivery, message.sent_at = "sending", datetime.now(UTC) - timedelta(minutes=5)
    db.flush()
    assert ctl._detail(db, admin, thread).messages[-1].delivery == "unconfirmed"


def test_an_email_that_lands_while_we_send_is_still_waiting(db, monkeypatch):
    thread, admin = _arrive(db), _admin(db)
    later = datetime.now(UTC)

    def send(mail):
        intake.store_email(db, _mail("One more thing"), received_at=later)
        db.commit()
        return mail.message_id

    monkeypatch.setattr(sending, "send", send)
    detail = _reply(db, admin, thread)
    assert (detail.thread.status, detail.thread.waiting_since) == ("waiting_on_admin", later)


@pytest.mark.parametrize("body, files", [("  ", ()), ("x" * 10_001, ()), ("ok", [("run.exe", b"MZ")]), ("ok", [("a.png", b"not one")]),
                                         ("ok", [("a.txt", b"x" * (ctl.MAX_FILES_BYTES + 1))]), ("ok", [("a.txt", b"x")] * 6)])
def test_replies_that_cannot_be_sent_are_refused_before_anything_is_kept(db, sent, storage, body, files):
    thread = _arrive(db)
    assert _refused(_reply, db, _admin(db), thread, body, files=files) == 400
    assert sent == [] and storage == {}


def test_nothing_in_an_email_can_add_markup_to_our_reply(db, sent):
    thread = _arrive(db, _mail("<img src=x onerror=alert(1)>"))
    _reply(db, _admin(db), thread, "<b>hello</b>")
    assert "<img" not in sent[0].html and "<b>hello" not in sent[0].html


# --- The mail service --------------------------------------------------------


def _outgoing(**extra):
    return sending.OutgoingEmail(
        to_email="ama@example.com", to_name="Ama", subject="Re: Hi", body="Hello", signed_by="Esi",
        message_id="<ours@odos.market>", **extra,
    )


class _Smtp:
    fails: dict[str, Exception] = {}
    got: list = []

    def __init__(self, *_args, **_kwargs):
        self._step("connect")

    def _step(self, name):
        if name in self.fails:
            raise self.fails[name]

    def starttls(self, **_kwargs):
        self._step("starttls")

    def login(self, *_args):
        self._step("login")

    def send_message(self, message):
        self._step("send")
        self.got.append(message)

    def close(self):
        pass


@pytest.mark.parametrize(
    "step, error, expected",
    [
        ("connect", OSError(), sending.NotSent),
        ("login", smtplib.SMTPAuthenticationError(535, b"no"), sending.NotSent),
        ("starttls", TimeoutError(), sending.NotSent),
        ("send", smtplib.SMTPRecipientsRefused({}), sending.NotSent),
        ("send", smtplib.SMTPDataError(550, b"no"), sending.NotSent),
        ("send", smtplib.SMTPServerDisconnected(), sending.MayHaveBeenSent),
        ("send", TimeoutError(), sending.MayHaveBeenSent),
    ],
)
def test_smtp_failures_say_whether_it_may_have_gone(monkeypatch, step, error, expected):
    monkeypatch.setattr(settings, "support_smtp_user", "u")
    monkeypatch.setattr(settings, "support_smtp_password", "test-only")
    monkeypatch.setattr(smtplib, "SMTP", type("Broken", (_Smtp,), {"fails": {step: error}}))
    with pytest.raises(expected):
        sending.send(_outgoing())


def test_long_message_ids_reach_the_customer_as_they_are():
    """Outlook's run to 80 characters, and Python encodes anything that long."""
    ids = [f"<{letter * 76}@outlook.example.com>" for letter in "ab"]
    raw = sending.as_message(_outgoing(answers=ids[1], references=ids * 12)).as_bytes()
    head = raw.split(b"\r\n\r\n")[0].decode()
    assert f"In-Reply-To: {ids[1]}\r\n" in head and "=?utf-8?q?=3C" not in head
    assert head.split("References: ")[1].split("\r\n")[:2] == [ids[0], f" {ids[1]}"]
    assert max(map(len, raw.split(b"\r\n"))) < 998


def test_smtp_sends_a_proper_answer(monkeypatch):
    monkeypatch.setattr(settings, "support_smtp_user", "u")
    monkeypatch.setattr(settings, "support_smtp_password", "test-only")
    server = type("Works", (_Smtp,), {"fails": {}, "got": []})
    monkeypatch.setattr(smtplib, "SMTP", server)
    assert sending.send(_outgoing(answers="<q@x>", files=[("a.pdf", "application/pdf", b"%PDF")])) == "<ours@odos.market>"
    [message] = server.got
    assert message["In-Reply-To"] == "<q@x>"
    assert [part.get_filename() for part in message.iter_attachments()] == ["a.pdf"]


@pytest.mark.parametrize(
    "answer, expected",
    [(201, "<brevo@relay>"), (400, sending.NotSent), (503, sending.MayHaveBeenSent),
     (requests.ConnectTimeout(), sending.NotSent), (requests.ReadTimeout(), sending.MayHaveBeenSent)],
)
def test_without_smtp_the_ordinary_mail_service_is_used(monkeypatch, answer, expected):
    for name, value in (("brevo_api_key", "test-only"), ("brevo_sender_name", "ODOS"), ("brevo_sender_email", "a@b.co")):
        monkeypatch.setattr(settings, name, value)

    def post(*_args, **_kwargs):
        if isinstance(answer, Exception):
            raise answer
        response = requests.Response()
        response.status_code, response._content = answer, b'{"messageId": "<brevo@relay>"}'
        return response

    monkeypatch.setattr(sending.requests, "post", post)
    if isinstance(expected, str):
        assert sending.send(_outgoing()) == expected
    else:
        with pytest.raises(expected):
            sending.send(_outgoing())


def test_staging_keeps_replies_instead_of_sending_them(monkeypatch):
    kept = []
    monkeypatch.setattr(settings, "coolify_branch", "staging")
    monkeypatch.setattr("app.services.email_outbox.store_email", lambda **mail: kept.append(mail))
    monkeypatch.setattr(smtplib, "SMTP", lambda *a, **k: pytest.fail("sent a real email"))
    sending.send(_outgoing())
    assert kept[0]["to_email"] == "ama@example.com"


# --- Who the customer is, and the figures ------------------------------------


def _order(db, customer):
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8]}", user_id=customer.id, subtotal_amount=10, total_amount=12, payment_type="mobile_money", payment_label="MTN",
        address_full_name="A", address_phone="0", address_street="s", address_city="c", address_region="r",
    )
    db.add(order)
    db.flush()
    return order


def test_their_orders_show_beside_the_email_for_those_allowed_to_see_orders(db):
    customer = _person(db, email="ama@example.com")
    order = _order(db, customer)
    thread = _arrive(db)
    seen = ctl.open_thread(db, _admin(db), thread.id).customer
    assert (seen.user_id, seen.order_count, seen.orders[0].order_number) == (customer.id, 1, order.order_number)
    hidden = ctl.open_thread(db, _admin(db, "moderator"), thread.id).customer
    assert (hidden.orders, hidden.order_count) == (None, None)


def test_an_account_that_never_proved_the_address_is_not_shown(db):
    _person(db, email="ama@example.com").is_verified = False
    db.flush()
    assert ctl.open_thread(db, _admin(db), _arrive(db).id).customer is None


def test_opening_it_is_reading_it_only_for_somebody_who_can_answer(db):
    thread = _arrive(db)
    ctl.open_thread(db, _admin(db), thread.id)
    assert thread.unread_count == 0


def test_the_desk_says_who_answers_how_fast_and_whether_mail_arrives(db, sent):
    admin = _admin(db)
    for minutes, sender in ((10, "a@example.com"), (30, "b@example.com"), (50, "c@example.com")):
        _reply(db, admin, _arrive(db, _mail(sender=sender), at=datetime.now(UTC) - timedelta(minutes=minutes)))
    desk = ctl.desk(db)
    mine = next(person for person in desk.people if person.id == admin.id)
    assert mine.replies == 3 and 1795 <= mine.typical_reply_seconds <= 1810
    assert desk.mailbox.connected is False


def test_search_looks_inside_the_emails_and_percent_is_only_a_percent(db):
    thread = _arrive(db, _mail("The zebra shoes are torn, I want 50% back"))
    for term in ("zebra", "AMA@example", "my order", "50%"):
        assert thread.id in {t.id for t in ctl.list_threads(db, search=term)}, term
    assert thread.id not in {t.id for t in ctl.list_threads(db, search="zeb%shoes")}


def test_deleting_an_account_takes_the_person_out_of_their_emails(db, storage):
    customer = _person(db, email="ama@example.com")
    thread = _arrive(db, _mail(attachments=[IncomingAttachment("id.png", "image/png", PNG)], reply_to="x@y.co"))
    assert thread.customer_user_id == customer.id
    delete_account(db, customer)
    db.expire_all()
    thread = db.get(SupportEmailThread, thread.id)
    message = thread.messages[0]
    left = f"{thread.customer_email} {thread.customer_name} {message.from_email} {message.from_name} {message.reply_to}"
    assert "ama" not in left.lower() and message.attachments == []
    assert message.body == "Where is it?"


@pytest.mark.parametrize("proven", [True, False])
def test_deleting_an_account_finds_what_they_wrote_before_joining_only_if_the_address_is_theirs(db, proven):
    thread = _arrive(db)
    assert thread.customer_user_id is None
    customer = _person(db, email="ama@example.com")
    customer.is_verified = proven
    db.flush()
    delete_account(db, customer)
    db.expire_all()
    assert (db.get(SupportEmailThread, thread.id).customer_email != "ama@example.com") is proven


# --- Over HTTP ---------------------------------------------------------------


def _client(db, user):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


@pytest.fixture(autouse=True)
def _no_overrides():
    yield
    app.dependency_overrides.clear()


def test_every_door_is_shut_to_people_outside_the_desk(db):
    thread = _arrive(db)
    base = "/api/admin/support-emails"
    any_id = uuid.uuid4()
    calls = [
        ("get", base, {}), ("get", f"{base}/desk", {}), ("get", f"{base}/{thread.id}", {}),
        ("get", f"{base}/attachments/{any_id}", {}),
        ("post", f"{base}/{thread.id}/reply", {"data": {"body": "x", "client_key": "12345678", "seen_count": 1}}),
        ("post", f"{base}/{thread.id}/messages/{any_id}/send-again", {"json": {"seen_count": 1}}),
        ("patch", f"{base}/{thread.id}/status", {"json": {"status": "resolved"}}),
        ("post", f"{base}/{thread.id}/assign", {"json": {"admin_user_id": str(any_id)}}),
        ("patch", f"{base}/{thread.id}/spam", {"json": {"spam": True}}),
        ("get", f"{base}/saved-replies", {}), ("post", f"{base}/saved-replies", {"json": {"title": "a", "body": "b"}}),
        ("put", f"{base}/saved-replies/{any_id}", {"json": {"title": "a", "body": "b"}}),
        ("delete", f"{base}/saved-replies/{any_id}", {}),
    ]
    doors = [route for route in app.routes if route.path.startswith("/api/admin/support-emails")]
    assert len(doors) == len(calls), "a new door needs a line here"
    for outsider in (_person(db), _admin(db, "inventory")):
        client = _client(db, outsider)
        assert [getattr(client, method)(url, **kw).status_code for method, url, kw in calls] == [403] * len(calls)


def test_a_reply_with_a_file_over_http(db, sent, storage):
    thread, admin = _arrive(db), _admin(db)
    client = _client(db, admin)
    seen = client.get(f"/api/admin/support-emails/{thread.id}").json()["thread"]["message_count"]
    answer = client.post(
        f"/api/admin/support-emails/{thread.id}/reply",
        data={"body": "Here", "client_key": "abcdefgh1", "seen_count": seen},
        files=[("files", ("café receipt.pdf", b"%PDF-1", "application/pdf"))],
    )
    assert answer.status_code == 200, answer.text
    file = answer.json()["messages"][-1]["attachments"][0]
    served = client.get(f"/api/admin/support-emails/attachments/{file['id']}")
    assert served.content == b"%PDF-1"
    assert served.headers["x-content-type-options"] == "nosniff"
    assert re.match(r"inline; filename\*=UTF-8''caf%C3%A9", served.headers["content-disposition"])


def test_saved_replies_are_shared_by_the_team(db):
    base = "/api/admin/support-emails/saved-replies"
    client = _client(db, _admin(db))
    assert "Ask for the order number" in [reply["title"] for reply in client.get(base).json()]
    added = client.post(base, json={"title": " Late  rider ", "body": "Hello {name},\n\nSorry."}).json()
    assert (added["title"], added["body"]) == ("Late rider", "Hello {name},\n\nSorry.")
    assert client.put(f"{base}/{added['id']}", json={"title": "Late", "body": "x"}).json()["title"] == "Late"
    client = _client(db, _admin(db))
    assert added["id"] in [reply["id"] for reply in client.get(base).json()], "a colleague sees it too"
    assert client.delete(f"{base}/{added['id']}").status_code == 204
    assert client.delete(f"{base}/{added['id']}").status_code == 404
    assert client.post(base, json={"title": "  ", "body": "x"}).status_code == 422
