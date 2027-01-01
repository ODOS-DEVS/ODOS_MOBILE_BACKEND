"""Turns an email's bytes into what the support desk shows.

Only words come out, never HTML: an email is written by a stranger, and the page
that shows it is signed in as an administrator.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from email import message_from_bytes, policy
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser

MAX_BODY_CHARS = 100_000
#: Only the first of this is read. A newsletter's markup is a tenth of it.
MAX_HTML_CHARS = 1_000_000
MAX_ATTACHMENTS = 100
MAX_QUOTE_DEPTH = 5
#: Below this an unnamed picture is a tracking dot or a divider.
SMALLEST_INLINE_IMAGE = 3_000

_ADDRESS = re.compile(r"[^\s<>\"'(),:;@\[\]]+@[\w.-]+\.\w+")
_IN_BRACKETS = re.compile(r"<\s*([^<>\s@]+@[^<>\s@]+)\s*>")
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
    #: Where it was put once kept. Empty: only in Gmail.
    storage_key: str | None = None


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


def _as_written(message: EmailMessage, *names: str) -> str:
    """Headers exactly as they came, for when they are too broken to be understood."""
    wanted = {name.lower() for name in names}
    return clean("\n".join(str(value) for name, value in message.raw_items() if name.lower() in wanted))


def _sender(message: EmailMessage) -> tuple[str, str]:
    """(name, address). Names like `Ama [VIP]`, `Ama; Shop` or `Ama @ Shop` break the
    standard readers, which then give no address or a wrong one. What is in the last
    <brackets> is the address whatever comes before it."""
    written = " ".join(_as_written(message, "From").split())
    bracketed = list(_IN_BRACKETS.finditer(written))
    if bracketed:
        name, address = written[: bracketed[-1].start()].strip(), bracketed[-1].group(1)
    else:
        name, address = parseaddr(written)
    if "@" not in address:
        loose = _ADDRESS.search(written)
        name, address = "", loose.group(0) if loose else ""
    try:
        name = clean(str(make_header(decode_header(name)))).strip().strip('"')
    except (LookupError, ValueError, HeaderParseError):
        name = ""
    return name, address.strip().lower()[:320]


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
    # The sender chooses some of the words in it, such as `smtp.mailfrom=dmarc=pass@x.com`,
    # so only a clause that starts with the verdict is one, and quotes and comments are not read.
    clauses = [clause.strip() for clause in re.sub(r'"(?:\\.|[^"\\])*"|\([^()]*\)', "", results[0]).split(";")]
    verdicts = [found.group(1).lower() for clause in clauses if (found := re.match(r"dmarc=(\w+)", clause, re.IGNORECASE))]
    if verdicts:
        return all(verdict == "pass" for verdict in verdicts)
    domain = _sender(message)[1].rpartition("@")[2]
    signed = [
        found.group(1)
        for clause in clauses
        if (found := re.match(r"dkim=pass\b.*?\sheader\.i=\S*?@([\w.-]+)", clause, re.IGNORECASE | re.DOTALL))
    ]
    return any(domain == name.lower() or domain.endswith(f".{name.lower()}") for name in signed) if domain else None


class _Words(HTMLParser):
    """The words of an HTML email, with quoted parts marked `>` as plain text marks them."""

    BLOCKS = frozenset(["p", "div", "tr", "table", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "header", "footer", "pre", "blockquote"])
    HIDDEN = frozenset(["style", "script", "title", "template"])

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.lines: list[tuple[int, str]] = []
        #: The line so far, in pieces: joining on every piece makes a long line take minutes.
        self.line: list[str] = []
        self.depth = 0
        self.hidden: str | None = None
        self.link: tuple[str, int] | None = None

    def _break(self, *, blank: bool = False) -> None:
        line = _SPACES.sub(" ", "".join(self.line)).strip()
        if line or blank:
            self.lines.append((min(self.depth, MAX_QUOTE_DEPTH), line))
        self.line = []
        self.link = (self.link[0], 0) if self.link else None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.HIDDEN:
            self.hidden = self.hidden or tag
            return
        if tag == "br":
            self._break(blank=True)
        elif tag in self.BLOCKS:
            self._break(blank=tag == "p" and bool(self.lines) and self.lines[-1][1] != "")
            self.depth += tag == "blockquote"
        elif tag == "li":
            self._break()
            self.line = ["• "]
        elif tag in {"td", "th"} and self.line:
            self.line.append("  ")
        elif tag == "a":
            self.link = (dict(attrs).get("href") or "", len(self.line))

    def handle_endtag(self, tag: str) -> None:
        if tag in self.HIDDEN:
            self.hidden = None if self.hidden == tag else self.hidden
        elif tag == "a" and self.link:
            address, start = self.link
            self.link = None
            words = "".join(self.line[start:]).strip()
            # Shown, so nobody has to trust what a link claims to be.
            if address.lower().startswith(("http://", "https://")) and words and words not in address:
                self.line.append(f" ({address[:500]})")
        elif tag in self.BLOCKS or tag == "li":
            self._break()
            if tag == "blockquote":
                self.depth = max(0, self.depth - 1)

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.line.append(re.sub(r"\s+", " ", data))

    def text(self) -> str:
        self._break()
        return "\n".join(f"{'> ' * depth}{line}".rstrip() for depth, line in self.lines)


def words_of_html(html: str) -> str:
    reader = _Words()
    reader.feed(html[:MAX_HTML_CHARS])
    reader.close()
    return re.sub(r"\n{3,}", "\n\n", reader.text()).strip()


def split_quoted(text: str) -> tuple[str, str]:
    """(what the person wrote now, the earlier emails repeated underneath).

    Only a tail is taken off. Someone answering line by line between the quotes
    has their words everywhere, so nothing is hidden from that email.
    """
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if _ORIGINAL.match(line):
            return _parts(lines, index)
        if _HEADER_BLOCK.match(line) and _HEADER_NEXT.match(next((r for r in lines[index + 1 : index + 4] if r.strip()), "")):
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


def _content(part: EmailMessage) -> tuple[str, list[IncomingAttachment]]:
    """Every word and every file, in the order they were written.

    Mail apps put a photo between two pieces of text, so the first text is not all of it.
    """
    kind, name = part.get_content_type(), one_line(part.get_filename() or "", 200)
    if part.get_content_maintype() == "multipart" and part.is_multipart():
        inside = [_content(child) for child in part.iter_parts()]
        texts = [text for text, _ in inside if text]
        if kind == "multipart/alternative":
            texts = texts[:1]  # The same words twice, plain and then styled.
        return "\n\n".join(texts), [file for _, files in inside for file in files]
    if part.get_content_maintype() == "multipart":
        return _text_of(part).strip(), []  # Cut off before its first part.
    if kind in {"text/plain", "text/html"} and not name and part.get_content_disposition() != "attachment":
        text = _text_of(part)
        return (words_of_html(text) if kind == "text/html" else text.strip()), []
    if kind == "message/rfc822":
        inner = part.get_payload(0) if part.is_multipart() else None
        data = inner.as_bytes() if inner is not None else b""
        name = name or "forwarded-email.eml"
    else:
        data = part.get_payload(decode=True) or b""
    if not data or (not name and kind.startswith("image/") and len(data) < SMALLEST_INLINE_IMAGE):
        return "", []
    return "", [IncomingAttachment(filename=name or ("picture" if kind.startswith("image/") else "file"), content_type=kind[:120], data=data)]


def addressed_to(headers: bytes | EmailMessage) -> list[str]:
    """Every address an email was sent to, including the one it was forwarded for."""
    message = message_from_bytes(headers, policy=policy.default) if isinstance(headers, bytes) else headers
    names = ("Delivered-To", "X-Original-To", "To", "Cc")
    loose = [address.lower()[:320] for address in _ADDRESS.findall(_as_written(message, *names))]
    return list(dict.fromkeys([*_addresses(message, *names), *loose]))


def sent_by(headers: bytes) -> str:
    return _sender(message_from_bytes(headers, policy=policy.default))[1]


def parse_email(raw: bytes, *, with_content: bool = True) -> IncomingEmail:
    """`with_content` off reads the headers only, for an email whose body can't be read."""
    message = message_from_bytes(raw, policy=policy.default)
    from_name, from_email = _sender(message)
    own_id = _MESSAGE_ID.search(_header(message, "Message-ID"))
    reply_to = next(iter(_addresses(message, "Reply-To")), None)
    text, attachments = _content(message) if with_content else ("", [])
    body, quoted = split_quoted(text[:MAX_BODY_CHARS])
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
        attachments=attachments[:MAX_ATTACHMENTS],
    )
