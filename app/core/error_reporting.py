"""Error reporting to GlitchTip (Sentry-protocol compatible).

Off unless SENTRY_DSN is set, so local runs, CI and tests send nothing.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from app.core.config import settings

logger = logging.getLogger(__name__)

_SENSITIVE = ("authorization", "cookie", "x-api-key", "password", "token", "secret", "code", "invite")


_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_TOKEN = re.compile(r"\b[A-Za-z0-9_-]{32,}\b")


def _redact_text(text: str) -> str:
    for pattern in (_TOKEN, _EMAIL, _PHONE):
        text = pattern.sub("[Filtered]", text)
    return text


def _scrub_log(log: dict, hint: dict) -> dict:
    """Redact emails, phone numbers and long tokens from a log record."""
    if isinstance(log.get("body"), str):
        log["body"] = _redact_text(log["body"])
    attributes = log.get("attributes")
    if isinstance(attributes, dict):
        for key, value in list(attributes.items()):
            if any(s in key.lower() for s in _SENSITIVE):
                attributes[key] = "[Filtered]"
            elif isinstance(value, str):
                attributes[key] = _redact_text(value)
    return log


def _scrub_query(query: str) -> str:
    """Redact the value of any sensitive-looking query parameter."""
    pairs = parse_qsl(query, keep_blank_values=True)
    return urlencode(
        [
            (k, "[Filtered]" if any(s in k.lower() for s in _SENSITIVE) else v)
            for k, v in pairs
        ]
    )


def _scrub(event: dict, hint: dict) -> dict:
    """Drop credentials from request headers and bodies before they leave."""
    request = event.get("request") or {}
    headers = request.get("headers")
    if isinstance(headers, dict):
        for key in list(headers):
            if any(s in key.lower() for s in _SENSITIVE):
                headers[key] = "[Filtered]"
    request.pop("cookies", None)
    request.pop("data", None)
    # Reset and verification tokens can travel in the query string.
    if isinstance(request.get("query_string"), str):
        request["query_string"] = _scrub_query(request["query_string"])
    if isinstance(request.get("url"), str):
        parts = urlsplit(request["url"])
        request["url"] = urlunsplit(parts._replace(query=_scrub_query(parts.query)))
    return event


def init_error_reporting(service: str) -> None:
    if not settings.sentry_dsn:
        return
    try:
        import sentry_sdk
        from sentry_sdk.integrations.logging import LoggingIntegration
        from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber
    except ImportError:
        logger.warning("SENTRY_DSN is set but sentry-sdk is not installed")
        return

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        release=settings.source_commit or None,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        send_default_pii=False,
        enable_logs=settings.sentry_enable_logs,
        before_send_log=_scrub_log,
        integrations=[LoggingIntegration(sentry_logs_level=logging.WARNING)],
        event_scrubber=EventScrubber(
            denylist=DEFAULT_DENYLIST + list(_SENSITIVE), recursive=True
        ),
        before_send=_scrub,
        before_send_transaction=_scrub,
    )
    sentry_sdk.set_tag("service", service)
