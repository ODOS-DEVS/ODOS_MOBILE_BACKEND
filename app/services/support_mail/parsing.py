"""Turns an email's bytes into what the support desk shows.

Only words come out, never HTML: an email is written by a stranger, and the page
that shows it is signed in as an administrator.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser

MAX_BODY_CHARS = 100_000
MAX_ATTACHMENTS = 20
#: Below this an unnamed picture is a tracking dot or a divider.
SMALLEST_INLINE_IMAGE = 3_000

_MESSAGE_ID = re.compile(r"<[^<>\s]+>")
_REPLY_PREFIX = re.compile(r"^\s*(?:(?:re|fw|fwd|aw|tr|sv)\s*(?:\[\d+\])?\s*:\s*)+", re.IGNORECASE)
_SPACES = re.compile(r"[ \t\xa0]+")
#: Control characters and halves of emoji: the database refuses the first NUL or surrogate.
_UNSTORABLE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")

_WROTE = re.compile(r"^(?:On|Le|El|Am)\b.{6,400}(?:wrote|écrit|escribió|schrieb)[^\n]{0,40}:\s*$", re.IGNORECASE | re.DOTALL)
_ORIGINAL = re.compile(r"^[\s>]*-{2,}\s*(?:original message|forwarded message)\s*-{2,}\s*$", re.IGNORECASE)
_HEADER_BLOCK = re.compile(r"^\*?From:\*?\s.+", re.IGNORECASE)
_HEADER_NEXT = re.compile(r"^\*?(?:Sent|Date|To|Subject):\*?\s", re.IGNORECASE)

_AUTOMATIC_SENDERS = {"mailer-daemon", "postmaster", "noreply", "no-reply", "donotreply", "do-not-reply"}


@dataclass
class IncomingAttachment:
    filename: str
    content_type: str
    data: bytes


@dataclass
class IncomingEmail:
    message_id: str
    from_email: str
    from_name: str | None
    subject: str
    body: str
    quoted: str
    recipients: list[str] = field(default_factory=list)
    copied_to: list[str] = field(default_factory=list)
    references: list[str] = field(default_factory=list)
    reply_to: str | None = None
    automatic: bool = False
    sender_confirmed: bool | None = None
    attachments: list[IncomingAttachment] = field(default_factory=list)


def clean(text: str) -> str:
    return _UNSTORABLE.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def one_line(text: str, limit: int) -> str:
    return " ".join(clean(text).split())[:limit]


def plain_subject(subject: str) -> str:
    """"Re: Fwd: Where is my order" and "where is my order" are one conversation."""
    return " ".join(_REPLY_PREFIX.sub("", subject).split()).casefold()


def _header(message: EmailMessage, name: str) -> str:
    """One header as text. A malformed one reads as empty rather than stopping the email."""
    try:
        return clean(str(message.get(name) or ""))
    except Exception:
        return ""


def _headers(message: EmailMessage, name: str) -> list[str]:
    try:
        return [clean(str(value)) for value in message.get_all(name) or []]
    except Exception:
        return []


def _addresses(message: EmailMessage, *names: str) -> list[str]:
    values = [value for name in names for value in _headers(message, name)]
    found = [address.strip().lower()[:320] for _, address in getaddresses(values) if "@" in address]
    return list(dict.fromkeys(found))


def _is_automatic(message: EmailMessage, sender: str) -> bool:
    """Newsletters, out-of-office notes and bounces: nobody is waiting for an answer."""
    submitted = _header(message, "Auto-Submitted").strip().lower()
    if submitted and not submitted.startswith("no"):
        return True
    if _header(message, "Precedence").strip().lower() in {"bulk", "junk", "list", "auto_reply"}:
        return True
    if any(_header(message, name) for name in ("X-Autoreply", "X-Autorespond", "List-Id", "List-Unsubscribe")):
        return True
    return sender.partition("@")[0] in _AUTOMATIC_SENDERS


def _sender_confirmed(message: EmailMessage) -> bool | None:
    """Gmail's own verdict on whether the From address is real.

    Only the topmost result counts, and only if Gmail wrote it: anything further
    down came with the email, and a forger can write "pass" as easily as we can.
    """
    results = _headers(message, "Authentication-Results")
    if not results or not results[0].strip().lower().startswith("mx.google.com"):
        return None
    verdict = re.search(r"\bdmarc=(\w+)", results[0], re.IGNORECASE)
    if verdict:
        return verdict.group(1).lower() == "pass"
    domain = parseaddr(_header(message, "From"))[1].rpartition("@")[2].lower()
    signed = re.findall(r"\bdkim=pass[^;]*header\.i=\S*?@([\w.-]+)", results[0], re.IGNORECASE)
    return any(domain == name.lower() or domain.endswith(f".{name.lower()}") for name in signed) if domain else None


class _Words(HTMLParser):
    """The words of an HTML email, with quoted parts marked `>` as plain text marks them."""

    BLOCKS = frozenset(["p", "div", "tr", "table", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header", "footer", "pre", "blockquote"])
    HIDDEN = frozenset(["style", "script", "head", "title", "template"])

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[tuple[int, str]] = []
        self.line = ""
        self.depth = 0
        self.hidden = 0
        self.link: tuple[str, int] | None = None

    def _break(self, *, blank: bool = False) -> None:
        if self.line.strip() or blank:
            self.lines.append((self.depth, _SPACES.sub(" ", self.line).strip()))
        self.line = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.HIDDEN:
            self.hidden += 1
            return
        if tag == "br":
            self._break(blank=True)
        elif tag in self.BLOCKS:
            self._break(blank=tag == "p" and bool(self.lines) and self.lines[-1][1] != "")
            self.depth += tag == "blockquote"
        elif tag == "li":
            self._break()
            self.line = "• "
        elif tag in {"td", "th"} and self.line.strip():
            self.line += "  "
        elif tag == "a":
            self.link = (dict(attrs).get("href") or "", len(self.line))

    def handle_endtag(self, tag: str) -> None:
        if tag in self.HIDDEN:
            self.hidden = max(0, self.hidden - 1)
        elif tag == "a" and self.link:
            address, start = self.link
            self.link = None
            words = self.line[start:].strip()
            # Shown, so nobody has to trust what a link claims to be.
            if address.lower().startswith(("http://", "https://")) and words and words not in address:
                self.line += f" ({address[:500]})"
        elif tag in self.BLOCKS or tag == "li":
            self._break()
            if tag == "blockquote":
                self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.line += re.sub(r"\s+", " ", data)

    def text(self) -> str:
        self._break()
        return "\n".join(f"{'> ' * depth}{line}".rstrip() for depth, line in self.lines)


def words_of_html(html: str) -> str:
    reader = _Words()
    reader.feed(html)
    reader.close()
    return re.sub(r"\n{3,}", "\n\n", reader.text()).strip()


def split_quoted(text: str) -> tuple[str, str]:
    """(what the person wrote now, the earlier emails repeated underneath).

    Only a tail is taken off. Someone answering line by line between the quotes
    has their words everywhere, so nothing is hidden from that email.
    """
    lines = text.split("\n")
    for index, line in enumerate(lines):
        rest = lines[index + 1 :]
        if _ORIGINAL.match(line):
            return _parts(lines, index)
        if _HEADER_BLOCK.match(line) and rest and _HEADER_NEXT.match(next((r for r in rest if r.strip()), "")):
            start = index - 1 if index and re.fullmatch(r"\s*_{5,}\s*", lines[index - 1]) else index
            return _parts(lines, start)
        # Mail apps fold "On Fri, Ama <ama@...> wrote:" over two or three lines.
        for folded in range(3):
            if _WROTE.match(" ".join(lines[index : index + folded + 1]).strip()):
                after = lines[index + folded + 1 :]
                if all(not r.strip() or r.lstrip().startswith(">") for r in after):
                    return _parts(lines, index)
    end = len(lines)
    while end and (not lines[end - 1].strip() or lines[end - 1].lstrip().startswith(">")):
        end -= 1
    return _parts(lines, end)


def _parts(lines: list[str], at: int) -> tuple[str, str]:
    return "\n".join(lines[:at]).strip(), "\n".join(lines[at:]).strip()


def _text_of(part: EmailMessage) -> str:
    data = part.get_payload(decode=True) or b""
    for charset in (part.get_content_charset() or "utf-8", "utf-8"):
        try:
            return clean(data.decode(charset))
        except (LookupError, UnicodeDecodeError):
            continue
    return clean(data.decode("latin-1"))


def _body_text(message: EmailMessage) -> str:
    plain = message.get_body(("plain",))
    text = _text_of(plain).strip() if plain is not None else ""
    if not text:
        html = message.get_body(("html",))
        text = words_of_html(_text_of(html)) if html is not None else ""
    return text[:MAX_BODY_CHARS]


def _attachments(message: EmailMessage) -> list[IncomingAttachment]:
    found: list[IncomingAttachment] = []
    bodies = {id(part) for part in (message.get_body(("plain",)), message.get_body(("html",))) if part is not None}
    parts = list(message.iter_parts()) if message.is_multipart() else []
    while parts and len(found) < MAX_ATTACHMENTS:
        part = parts.pop(0)
        kind = part.get_content_type()
        if part.get_content_maintype() == "multipart":
            parts = list(part.iter_parts()) + parts
            continue
        name = one_line(part.get_filename() or "", 200)
        if id(part) in bodies or (kind in {"text/plain", "text/html"} and not name):
            continue
        if kind == "message/rfc822":
            inner = part.get_payload(0) if part.is_multipart() else None
            data = inner.as_bytes() if inner is not None else b""
            name = name or "forwarded-email.eml"
        else:
            data = part.get_payload(decode=True) or b""
        if not data or (not name and kind.startswith("image/") and len(data) < SMALLEST_INLINE_IMAGE):
            continue
        fallback = f"{'picture' if kind.startswith('image/') else 'file'}-{len(found) + 1}"
        found.append(IncomingAttachment(filename=name or fallback, content_type=kind[:120], data=data))
    return found


def addressed_to(headers: bytes | EmailMessage) -> list[str]:
    """Every address an email was sent to, including the one it was forwarded for."""
    message = message_from_bytes(headers, policy=policy.default) if isinstance(headers, bytes) else headers
    return _addresses(message, "Delivered-To", "X-Original-To", "To", "Cc")


def sent_by(headers: bytes) -> str:
    return next(iter(_addresses(message_from_bytes(headers, policy=policy.default), "From")), "")


def parse_email(raw: bytes, *, with_content: bool = True) -> IncomingEmail:
    """`with_content` off reads the headers only, for an email whose body can't be read."""
    message = message_from_bytes(raw, policy=policy.default)
    from_name, _ = parseaddr(_header(message, "From"))
    from_email = next(iter(_addresses(message, "From")), "")
    own_id = _MESSAGE_ID.search(_header(message, "Message-ID"))
    reply_to = next(iter(_addresses(message, "Reply-To")), None)
    text = _body_text(message) if with_content else ""
    body, quoted = split_quoted(text)
    references = _MESSAGE_ID.findall(f"{_header(message, 'References')} {_header(message, 'In-Reply-To')}")
    return IncomingEmail(
        message_id=own_id.group(0)[:998] if own_id else f"<{hashlib.sha256(raw).hexdigest()}@no-message-id>",
        from_email=from_email,
        from_name=one_line(from_name, 200) or None,
        subject=one_line(_header(message, "Subject"), 300),
        body=body,
        quoted=quoted,
        recipients=addressed_to(message),
        copied_to=_addresses(message, "Cc"),
        references=list(dict.fromkeys(reference[:998] for reference in references))[-50:],
        reply_to=reply_to if reply_to and reply_to != from_email else None,
        automatic=_is_automatic(message, from_email),
        sender_confirmed=_sender_confirmed(message),
        attachments=_attachments(message) if with_content else [],
    )
