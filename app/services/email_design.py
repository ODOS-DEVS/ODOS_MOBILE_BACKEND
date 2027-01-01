"""How every email ODOS sends looks.

White and orange, the ODOS logo on top and a way to reach a person at the foot.

Layout is tables with inline styles, because Outlook ignores most other CSS. The
<style> block only adds what an inbox may drop without harm: the dark colours
and the tighter margins on a phone.
"""

from __future__ import annotations

import re
from html import escape, unescape
from urllib.parse import quote

from app.core.config import settings

ORANGE = "#FF6A2B"
INK = "#17191C"
BODY = "#3F444B"
MUTED = "#666C75"
PAGE = "#F3F4F6"
CARD = "#FFFFFF"
SOFT = "#F6F7F8"
LINE = "#E6E8EB"

FONT = "Montserrat,-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"

SUPPORT_PHONE = "+233 54 187 4005"
SUPPORT_WHATSAPP_URL = "https://wa.me/233541874005"

_DARK_AND_SMALL = """\
:root{color-scheme:light dark;supported-color-schemes:light dark}
@media (max-width:480px){
.o-gutter{padding-left:22px!important;padding-right:22px!important}
.o-page{padding:0!important}
.o-card{border-radius:0!important}
.o-code{font-size:34px!important;letter-spacing:7px!important}
.o-button a{display:block!important;text-align:center!important}
.o-button{width:100%!important}
}
@media (prefers-color-scheme:dark){
.o-page{background:#0E0F11!important}
.o-card{background:#191B1F!important}
.o-soft{background:#24272C!important}
.o-line{border-color:#30343A!important}
.o-ink,.o-ink strong{color:#F6F7F8!important}
.o-body{color:#CDD1D6!important}
.o-muted{color:#A2A8B0!important}
.o-button td{background:#FF6A2B!important}
.o-button a{color:#17191C!important}
}"""

_NOT_WORDS = re.compile(r"<(style|head|title)\b.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")


def html_to_text(fragment: str) -> str:
    """The words of an HTML fragment, for the plain-text part of an email."""
    return unescape(_TAG.sub("", _NOT_WORDS.sub("", fragment)))


def storefront_url() -> str:
    """Where this environment's emails send people.

    Read on every call: fixed at import it once walked staging's testers onto
    the live site, where a test password reset was a real one.
    """
    return settings.storefront_url.strip().rstrip("/") or "https://odos.market"


def support_email() -> str:
    """The mailbox a person reads. Replies to any ODOS email go here."""
    return settings.support_email.strip() or "support@odos.market"


def mail_link(address: str, *, subject: str | None = None) -> str:
    href = f"mailto:{address}" + (f"?subject={quote(subject)}" if subject else "")
    return (
        f'<a class="o-ink" href="{escape(href)}" style="color:{INK};font-weight:600;'
        f'text-decoration:underline;">{escape(address)}</a>'
    )


def greeting_name(full_name: str | None) -> str:
    """First name only, safe for HTML: "Hi Ama", never "Hi Ama Serwaa Mensah"."""
    cleaned = (full_name or "").strip()
    return escape(cleaned.split()[0]) if cleaned else "there"


def headline(text_html: str) -> str:
    return (
        f'<h1 class="o-ink" style="margin:0 0 12px;font-family:{FONT};font-size:24px;line-height:31px;'
        f'font-weight:700;color:{INK};">{text_html}</h1>'
    )


def paragraph(text_html: str, *, last: bool = False) -> str:
    return (
        f'<p class="o-body" style="margin:0 0 {0 if last else 16}px;font-family:{FONT};font-size:15px;'
        f'line-height:24px;color:{BODY};">{text_html}</p>'
    )


def small_print(text_html: str, *, last: bool = False) -> str:
    return (
        f'<p class="o-muted" style="margin:0 0 {0 if last else 8}px;font-family:{FONT};font-size:13px;'
        f'line-height:21px;color:{MUTED};">{text_html}</p>'
    )


def code_block(code: str) -> str:
    """One run of text, so a press and hold copies the whole code."""
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:24px 0;"><tr>'
        f'<td class="o-soft" align="center" style="background:{SOFT};border-radius:12px;padding:24px 8px;">'
        f'<span class="o-code o-ink" style="font-family:{FONT};font-size:40px;line-height:46px;font-weight:700;'
        f'letter-spacing:10px;color:{INK};">{escape(code)}</span></td></tr></table>'
    )


def button(label: str, url: str) -> str:
    return (
        '<table role="presentation" class="o-button" cellpadding="0" cellspacing="0" style="margin:24px 0;"><tr>'
        f'<td style="background:{INK};border-radius:10px;">'
        f'<a href="{escape(url)}" style="display:inline-block;padding:14px 26px;font-family:{FONT};font-size:15px;'
        f'line-height:20px;font-weight:600;color:#FFFFFF;text-decoration:none;">{escape(label)}</a>'
        "</td></tr></table>"
    )


def facts(rows: list[tuple[str, str]]) -> str:
    """What the email is about, one fact to a line."""
    lines = "".join(
        f'<tr><td class="o-muted o-line" width="34%" style="padding:11px 14px 11px 0;{edge}font-family:{FONT};'
        f'font-size:13px;line-height:20px;color:{MUTED};vertical-align:top;">{escape(label)}</td>'
        f'<td class="o-ink o-line" style="padding:11px 0;{edge}font-family:{FONT};font-size:14px;line-height:20px;'
        f'font-weight:600;color:{INK};vertical-align:top;word-break:break-word;">{escape(value)}</td></tr>'
        for index, (label, value) in enumerate(rows)
        for edge in (f"border-top:1px solid {LINE};" if index else "",)
    )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:20px 0;"><tr>'
        f'<td class="o-soft" style="background:{SOFT};border-radius:12px;padding:6px 18px;">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0">{lines}</table>'
        "</td></tr></table>"
    )


def quoted(label: str, words: str) -> str:
    """Something a person at ODOS wrote, kept in their words and line breaks."""
    lines = "<br>".join(escape(line) for line in words.splitlines())
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin:20px 0;"><tr>'
        f'<td class="o-soft" style="background:{SOFT};border-radius:12px;padding:16px 18px;">'
        f'<div class="o-muted" style="font-family:{FONT};font-size:13px;line-height:20px;color:{MUTED};">{escape(label)}</div>'
        f'<div class="o-ink" style="margin-top:4px;font-family:{FONT};font-size:15px;line-height:24px;color:{INK};">{lines}</div>'
        "</td></tr></table>"
    )


def _footer(reason: str, *, for_staff: bool) -> str:
    site = storefront_url()
    link = f'class="o-muted" style="color:{MUTED};text-decoration:underline;"'
    reach = (
        ""
        if for_staff
        else (
            f'<p class="o-body" style="margin:0 0 14px;font-size:13px;line-height:21px;color:{BODY};">'
            f"<strong class=\"o-ink\" style=\"color:{INK};\">Need a hand?</strong> Reply to this email and a person will answer, "
            f'or <a class="o-ink" href="{SUPPORT_WHATSAPP_URL}" style="color:{INK};font-weight:600;text-decoration:underline;">'
            f"message us on WhatsApp</a> at {SUPPORT_PHONE.replace(' ', '&nbsp;')}.</p>"
        )
    )
    links = (
        f'<a href="{site}" {link}>odos.market</a>'
        if for_staff
        else (
            f'<a href="{site}" {link}>odos.market</a> &nbsp;&nbsp; '
            f'<a href="{site}/help" {link}>Help</a> &nbsp;&nbsp; '
            f'<a href="{site}/privacy" {link}>Privacy</a>'
        )
    )
    return (
        f'<div style="font-family:{FONT};">{reach}'
        f'<p class="o-muted" style="margin:0;font-size:12px;line-height:20px;color:{MUTED};">{escape(reason)}<br>{links}</p></div>'
    )


def page(*, preview: str, body: str, reason: str, for_staff: bool = False) -> str:
    """The whole email. `preview` is the line an inbox shows after the subject,
    `reason` says why the person got it."""
    # Keeps an inbox from filling the preview with the first lines of the body.
    quiet = "&#8199;&#847; " * 40
    return f"""\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<title>ODOS</title>
<style>{_DARK_AND_SMALL}</style>
</head>
<body class="o-page" style="margin:0;padding:0;background:{PAGE};">
<div style="display:none;max-height:0;overflow:hidden;mso-hide:all;">{escape(preview)}{quiet}</div>
<table role="presentation" class="o-page" width="100%" cellpadding="0" cellspacing="0" style="background:{PAGE};">
<tr><td class="o-page" align="center" style="padding:32px 12px;">
<table role="presentation" class="o-card" width="560" cellpadding="0" cellspacing="0" style="width:100%;max-width:560px;background:{CARD};border-radius:16px;overflow:hidden;">
<tr><td class="o-gutter" bgcolor="{ORANGE}" style="background:{ORANGE};padding:22px 40px;">
<a href="{storefront_url()}" style="text-decoration:none;"><img src="{storefront_url()}/email/odos.png" width="86" height="32" alt="odos." style="display:block;border:0;font-family:{FONT};font-size:26px;line-height:32px;font-weight:700;color:#FFFFFF;"></a>
</td></tr>
<tr><td class="o-gutter" style="padding:36px 40px 32px;">{body}</td></tr>
<tr><td class="o-gutter" style="padding:0 40px 34px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr><td class="o-line" style="border-top:1px solid {LINE};padding-top:22px;">{_footer(reason, for_staff=for_staff)}</td></tr></table></td></tr>
</table>
</td></tr>
</table>
</body>
</html>"""
