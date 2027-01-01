"""What an email becomes on the support desk. Emails are written by strangers."""

from __future__ import annotations

import time
from email.message import EmailMessage

import pytest

from app.services.support_mail.parsing import (
    addressed_to,
    parse_email,
    plain_subject,
    sent_by,
    split_quoted,
    words_of_html,
)

GOOGLE = "mx.google.com; dkim=pass header.i=@gmail.com header.s=1; dmarc=pass (p=NONE) header.from=gmail.com"


def _raw(body="Hello, I have not received my order.", *, html=None, files=(), **headers) -> bytes:
    mail = EmailMessage()
    defaults = {"From": "Ama Mensah <Ama@Example.com>", "To": "support@odos.market", "Subject": "Where is my order",
                "Message-ID": "<one@mail.example.com>"}
    for name, value in {**defaults, **{k.replace("_", "-"): v for k, v in headers.items()}}.items():
        if value is not None:
            mail[name] = value
    mail.set_content(body)
    if html:
        mail.add_alternative(html, subtype="html")
    for name, kind, data in files:
        main, _, sub = kind.partition("/")
        mail.add_attachment(data, maintype=main, subtype=sub, filename=name)
    return mail.as_bytes()


def test_an_ordinary_email():
    mail = parse_email(_raw(References="<a@x> <b@x>", In_Reply_To="<b@x>", Cc="Kofi <kofi@example.com>"))
    assert (mail.from_email, mail.from_name) == ("ama@example.com", "Ama Mensah")
    assert (mail.subject, mail.body) == ("Where is my order", "Hello, I have not received my order.")
    assert mail.references == ["<a@x>", "<b@x>"]
    assert mail.copied_to == ["kofi@example.com"]
    assert mail.automatic is False and mail.sender_confirmed is None


def test_the_address_it_was_forwarded_for_counts():
    raw = b"Delivered-To: support@odos.market\r\n" + _raw(To="undisclosed-recipients:;")
    assert "support@odos.market" in parse_email(raw).recipients


@pytest.mark.parametrize(
    "text",
    [
        "Thanks!\n\nOn Fri, 1 Jan 2027 at 15:32, ODOS Support <support@odos.market> wrote:\n> Hello Ama,\n> it is coming.",
        "Thanks!\n\nOn Fri, 1 Jan 2027 at 15:32, ODOS Support\n<support@odos.market> wrote:\n\n> Hello Ama",
        "Thanks!\n\n-----Original Message-----\nFrom: ODOS\nHello Ama",
        "Thanks!\n\n________________________________\nFrom: ODOS Support <support@odos.market>\nSent: Friday\nHello Ama",
        "Thanks!\n\n> Hello Ama\n>\n> it is coming",
    ],
)
def test_the_earlier_emails_are_kept_apart(text):
    body, quoted = split_quoted(text)
    assert body == "Thanks!"
    assert "Hello Ama" in quoted


@pytest.mark.parametrize(
    "text",
    [
        "On Monday I wrote:\nplease cancel it",
        "> Which size?\nMedium\n> Which colour?\nBlack",
        "On Fri, 1 Jan 2027, ODOS Support wrote:\n> Which size?\nMedium please",
        "From: my sister\nshe wants one too",
    ],
)
def test_nothing_a_person_wrote_is_ever_hidden(text):
    assert split_quoted(text) == (text, "")


def test_html_becomes_words_and_nothing_else():
    words = words_of_html(
        "<head><title>x</title><style>p{color:red}</style></head><script>steal()</script>"
        "<p>Hello&nbsp;there</p><p>My order:<br>1 pair<br>of shoes</p><ul><li>Black</li><li>42</li></ul>"
        '<a href="https://evil.example/login">odos.market</a><img src=x onerror=alert(1)>'
        '<div class="gmail_quote">On Fri, 1 Jan 2027, ODOS Support wrote:<blockquote>Old words</blockquote></div>'
    )
    assert "steal" not in words and "color" not in words and "<" not in words
    assert "My order:\n1 pair\nof shoes" in words
    assert "• Black\n• 42" in words
    assert "odos.market (https://evil.example/login)" in words, "a link must show where it really goes"
    body, quoted = split_quoted(words)
    assert "Old words" in quoted and "Old words" not in body


def test_an_html_only_email_is_read():
    mail = EmailMessage()
    mail["From"] = "a@b.co"
    mail.set_content("<div>Hello<div>Second line</div></div>", subtype="html")
    assert parse_email(mail.as_bytes()).body == "Hello\nSecond line"


@pytest.mark.parametrize(
    "headers",
    [
        {"Auto_Submitted": "auto-replied"},
        {"Precedence": "bulk"},
        {"List_Unsubscribe": "<https://x.example>"},
        {"From": "Mail Delivery <MAILER-DAEMON@mail.example.com>"},
        {"From": "no-reply@shop.example"},
    ],
)
def test_mail_nobody_wrote_by_hand_is_recognised(headers):
    assert parse_email(_raw(**headers)).automatic is True


def test_auto_submitted_no_is_a_person():
    assert parse_email(_raw(Auto_Submitted="no")).automatic is False


def test_only_gmails_own_verdict_on_the_sender_counts():
    assert parse_email(b"Authentication-Results: " + GOOGLE.encode() + b"\r\n" + _raw()).sender_confirmed is True
    failed = GOOGLE.replace("dmarc=pass", "dmarc=fail").encode()
    forged = b"Authentication-Results: " + failed + b"\r\nAuthentication-Results: " + GOOGLE.encode() + b"\r\n"
    assert parse_email(forged + _raw()).sender_confirmed is False
    assert parse_email(b"Authentication-Results: mail.evil.example; dmarc=pass\r\n" + _raw()).sender_confirmed is None


def test_without_dmarc_the_signature_must_be_the_senders_own():
    verdict = b"Authentication-Results: mx.google.com; dkim=pass header.i=@%s header.s=1; spf=pass\r\n"
    assert parse_email(verdict % b"example.com" + _raw()).sender_confirmed is True
    assert parse_email(verdict % b"improvmx.net" + _raw()).sender_confirmed is False


@pytest.mark.parametrize("trick", [b"smtp.mailfrom=dmarc=pass@evil.example", b'smtp.mailfrom=";dmarc=pass;"@evil.example',
                                   b"spf=pass (google.com: ; dmarc=pass ) smtp.mailfrom=x"])
def test_words_a_forger_chose_are_not_gmails_verdict(trick):
    for real, expected in ((b"dmarc=fail (p=NONE) header.from=example.com", False), (b"arc=none", False)):
        verdict = b"Authentication-Results: mx.google.com; spf=pass " + trick + b"; " + real + b"\r\n"
        assert parse_email(verdict + _raw()).sender_confirmed is expected


@pytest.mark.parametrize("written, address", [
    ("Ama [VIP] <j@x.com>", "j@x.com"), ("Ama; Shop <j@x.com>", "j@x.com"), ("Ama @ Shop <J@x.com>", "j@x.com"),
    ('"support@odos.market" <j@x.com>', "j@x.com"), ('"a <b@c.de>" <j@x.com>', "j@x.com"), ("j@x.com", "j@x.com"),
    ("j@x.com (Ama)", "j@x.com"), ("Ama, Shop j@x.com", "j@x.com"), ("nobody", ""),
])
def test_the_sender_is_found_however_the_name_is_written(written, address):
    raw = f"From: {written}\r\nTo: support@odos.market\r\n\r\nhi".encode()
    assert parse_email(raw).from_email == address == sent_by(raw)


def test_a_senders_name_in_another_alphabet_is_read():
    raw = b"From: =?utf-8?b?S3dhbWUgw4k=?= <k@x.com>\r\n\r\nhi"
    assert (parse_email(raw).from_name, parse_email(raw).from_email) == ("Kwame \u00c9", "k@x.com")


def test_an_email_to_us_is_recognised_in_a_broken_header():
    for written in ("Odos [help] <support@odos.market>", "Odos; <support@odos.market>", "a b support@odos.market, ,<"):
        assert "support@odos.market" in addressed_to(f"To: {written}\r\n\r\n".encode()), written


def test_words_on_both_sides_of_a_photo_are_kept():
    """How Apple Mail writes it."""
    raw = (
        b"From: a@b.co\r\nContent-Type: multipart/mixed; boundary=x\r\n\r\n--x\r\nContent-Type: text/plain\r\n\r\nThis came:\r\n"
        b"--x\r\nContent-Type: image/png; name=a.png\r\n\r\n\x89PNG\r\n--x\r\nContent-Type: text/plain\r\n\r\nI want blue.\r\n--x--\r\n"
    )
    mail = parse_email(raw)
    assert mail.body == "This came:\n\nI want blue." and [f.filename for f in mail.attachments] == ["a.png"]


def test_an_email_that_is_only_a_file():
    mail = parse_email(b"From: a@b.co\r\nContent-Type: application/pdf; name=id.pdf\r\n\r\n%PDF-1.4")
    assert (mail.body, mail.attachments[0].filename) == ("", "id.pdf")


@pytest.mark.parametrize("html", ["<head><style>p{}</style><body><p>Hi</p>", "<head><head><title>x</title></head><p>Hi</p>", "<p>Hi</p><style>x"])
def test_untidy_html_still_reads(html):
    assert words_of_html(html) == "Hi"


@pytest.mark.parametrize("piece", ["x<b>", "<blockquote>x", "<a href=http://x.y>", "<td>x", "&amp;", "<", "From: a\n", "<br>"])
def test_a_hostile_email_cannot_hold_up_the_mailbox(piece):
    started = time.perf_counter()
    parse_email(b"From: a@b.co\r\nContent-Type: text/html\r\n\r\n" + (piece * (4_000_000 // len(piece))).encode())
    parse_email(b"From: a@b.co\r\nContent-Type: text/plain\r\n\r\n" + (piece * (4_000_000 // len(piece))).encode())
    assert time.perf_counter() - started < 15


def test_files_come_with_their_names_and_dots_do_not():
    mail = parse_email(_raw(files=[("receipt.pdf", "application/pdf", b"%PDF-1.4 x"), ("a/../b.png", "image/png", b"\x89PNG")]))
    assert [(f.filename, f.content_type) for f in mail.attachments] == [
        ("receipt.pdf", "application/pdf"), ("a/../b.png", "image/png"),
    ]
    dot = EmailMessage()
    dot["From"] = "a@b.co"
    dot.set_content("hi")
    dot.add_alternative("<p>hi</p><img src=cid:x>", subtype="html")
    dot.get_payload()[1].add_related(b"GIF89a tiny", "image", "gif", cid="<x>")
    assert parse_email(dot.as_bytes()).attachments == []


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\x00\xff\xfe not an email",
        b"From: =?utf-8?q?broken?= <x\r\nSubject: =?bogus?b?###?=\r\n\r\nhi",
        b"From: a@b.co\r\nContent-Type: text/plain; charset=made-up\r\n\r\ncaf\xe9",
        b"From: a@b.co\r\nContent-Type: multipart/mixed; boundary=x\r\n\r\nno parts here",
        b"From: a@b.co\r\nContent-Transfer-Encoding: base64\r\n\r\n!!!not base64!!!",
        b"From: a@b.co\r\nMessage-ID: no brackets\r\nDate: nonsense\r\n\r\nhi\x00there\x07",
    ],
)
def test_a_broken_email_still_reads_as_something_storable(raw):
    mail = parse_email(raw)
    assert mail.message_id.startswith("<")
    for text in (mail.subject, mail.body, mail.from_name or ""):
        assert "\x00" not in text
        text.encode("utf-8")


def test_the_same_bytes_without_an_id_are_the_same_email():
    assert parse_email(b"From: a@b.co\r\n\r\nhi").message_id == parse_email(b"From: a@b.co\r\n\r\nhi").message_id


def test_reply_prefixes_do_not_make_a_new_subject():
    assert plain_subject("RE: Fwd: re[2]: Where is  my order") == plain_subject("where is my order")
    assert plain_subject("Regarding refunds") == "regarding refunds"
