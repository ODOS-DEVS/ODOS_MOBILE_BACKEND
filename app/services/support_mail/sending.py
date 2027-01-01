"""Sends a support reply so it lands inside the customer's own conversation."""

from __future__ import annotations

import base64
import re
import smtplib
import ssl
from dataclasses import dataclass, field
from email import policy
from email.headerregistry import HeaderRegistry, UnstructuredHeader
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from html import escape

import requests

from app.core.config import settings
from app.services.email_design import support_email
from app.services.email_service import _brevo_endpoint

SENDER_NAME = "ODOS Support"
TIMEOUT_SECONDS = 30
_LINK = re.compile(r"https?://[^\s<>\"']+[^\s<>\"'.,;:!?)]")


class NotSent(Exception):
    """It did not go out. Sending again is safe."""


class MayHaveBeenSent(Exception):
    """The connection broke after the email was handed over."""


@dataclass
class OutgoingEmail:
    to_email: str
    to_name: str | None
    subject: str
    body: str
    signed_by: str
    message_id: str
    answers: str | None = None
    references: list[str] = field(default_factory=list)
    #: "On 1 January 2027 at 15:32, Ama wrote" and what they wrote.
    quoting: tuple[str, str] | None = None
    files: list[tuple[str, str, bytes]] = field(default_factory=list)

    @property
    def text(self) -> str:
        parts = [self.body, f"{self.signed_by}\n{SENDER_NAME}"]
        if self.quoting:
            intro, words = self.quoting
            parts.append(f"{intro}\n" + "\n".join(f"> {line}".rstrip() for line in words.split("\n")))
        return "\n\n".join(parts)

    @property
    def html(self) -> str:
        """Plain on purpose: a person answering, not an announcement."""
        written = "".join(f"<p style=\"margin:0 0 14px;\">{_lines(p)}</p>" for p in re.split(r"\n{2,}", self.body))
        quoted = ""
        if self.quoting:
            intro, words = self.quoting
            quoted = (
                f'<div class="gmail_quote"><div style="margin:20px 0 6px;color:#6b6760;">{escape(intro)}</div>'
                '<blockquote class="gmail_quote" style="margin:0;padding-left:12px;border-left:2px solid #d9d5cd;color:#6b6760;">'
                f"{_lines(words)}</blockquote></div>"
            )
        return (
            '<div style="font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Arial,sans-serif;'
            'font-size:15px;line-height:23px;">'
            f'{written}<p style="margin:0;">{escape(self.signed_by)}<br><strong>{SENDER_NAME}</strong></p>{quoted}</div>'
        )


def new_message_id() -> str:
    return make_msgid(domain=support_email().rpartition("@")[2])


def send(mail: OutgoingEmail) -> str:
    """Returns the Message-ID the customer received it under."""
    from app.services.email_outbox import outbox_is_active, store_email

    if outbox_is_active():
        store_email(
            to_email=mail.to_email, to_name=mail.to_name, subject=mail.subject,
            text_content=mail.text, html_content=mail.html,
        )
        return mail.message_id
    if settings.support_smtp_is_configured:
        return _send_by_smtp(mail)
    if settings.brevo_is_configured:
        return _send_by_api(mail)
    raise NotSent("Sending email isn't set up on this server.")


class _MessageIds(UnstructuredHeader):
    """One Message-ID to a line. Python encodes any longer than 78 characters, as Outlook's
    are, and then no mail app recognises the conversation."""

    def fold(self, *, policy: policy.EmailPolicy) -> str:
        return f"{self.name}: " + f"{policy.linesep} ".join(str(self).split()) + policy.linesep


_HEADERS = HeaderRegistry()
for _name in ("in-reply-to", "references"):
    _HEADERS.map_to_type(_name, _MessageIds)
_POLICY = policy.SMTP.clone(header_factory=_HEADERS)


def as_message(mail: OutgoingEmail) -> EmailMessage:
    message = EmailMessage(policy=_POLICY)
    message["From"] = formataddr((SENDER_NAME, support_email()))
    message["To"] = formataddr((mail.to_name or "", mail.to_email))
    message["Subject"] = mail.subject
    message["Message-ID"] = mail.message_id
    if mail.answers:
        earlier = [reference for reference in (*mail.references[-20:], mail.answers) if reference.isascii()]
        if mail.answers.isascii():
            message["In-Reply-To"] = mail.answers
        message["References"] = " ".join(dict.fromkeys(earlier))
    message.set_content(mail.text)
    message.add_alternative(mail.html, subtype="html")
    for filename, content_type, data in mail.files:
        kind, _, subtype = content_type.partition("/")
        message.add_attachment(data, maintype=kind, subtype=subtype, filename=filename)
    return message


def _send_by_smtp(mail: OutgoingEmail) -> str:
    message = as_message(mail)
    try:
        server = smtplib.SMTP(
            settings.support_smtp_host.strip(), settings.support_smtp_port, timeout=TIMEOUT_SECONDS
        )
    except OSError as exc:
        raise NotSent("The mail service isn't answering.") from exc
    try:
        try:
            server.starttls(context=ssl.create_default_context())
            server.login(settings.support_smtp_user.strip(), settings.support_smtp_password.strip())
        except smtplib.SMTPAuthenticationError as exc:
            raise NotSent("The mail service refused the sign-in. Its key may have been removed.") from exc
        except OSError as exc:
            raise NotSent("The mail service isn't answering.") from exc
        try:
            server.send_message(message)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError) as exc:
            raise NotSent("The mail service says this address doesn't accept email.") from exc
        except smtplib.SMTPResponseException as exc:
            raise NotSent(f"The mail service refused it (code {exc.smtp_code}).") from exc
        except OSError as exc:
            raise MayHaveBeenSent from exc
    finally:
        server.close()
    return mail.message_id


def _send_by_api(mail: OutgoingEmail) -> str:
    payload = {
        "sender": {"name": SENDER_NAME, "email": support_email()},
        "to": [{"email": mail.to_email, **({"name": mail.to_name} if mail.to_name else {})}],
        "subject": mail.subject,
        "htmlContent": mail.html,
        "textContent": mail.text,
    }
    if mail.files:
        payload["attachment"] = [
            {"name": filename, "content": base64.b64encode(data).decode()} for filename, _, data in mail.files
        ]
    try:
        response = requests.post(
            _brevo_endpoint(),
            headers={"accept": "application/json", "api-key": settings.brevo_api_key},
            json=payload,
            timeout=TIMEOUT_SECONDS,
        )
    except requests.ConnectTimeout as exc:
        raise NotSent("The mail service isn't answering.") from exc
    except requests.RequestException as exc:
        raise MayHaveBeenSent from exc
    if response.status_code >= 500:
        raise MayHaveBeenSent
    if response.status_code not in (200, 201, 202):
        raise NotSent(f"The mail service refused it (code {response.status_code}).")
    try:
        return str(response.json().get("messageId") or mail.message_id)
    except ValueError:
        return mail.message_id


def _lines(words: str) -> str:
    linked = _LINK.sub(lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', escape(words, quote=False))
    return linked.replace("\n", "<br>")
