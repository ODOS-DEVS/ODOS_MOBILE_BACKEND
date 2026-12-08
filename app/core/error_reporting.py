"""Error reporting to GlitchTip (Sentry-protocol compatible).

Off unless SENTRY_DSN is set, so local runs, CI and tests send nothing.
"""

from __future__ import annotations

import logging

from app.core.config import settings

logger = logging.getLogger(__name__)

_SENSITIVE = ("authorization", "cookie", "x-api-key", "password", "token", "secret")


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
    return event


def init_error_reporting(service: str) -> None:
    if not settings.sentry_dsn:
        return
    try:
        import sentry_sdk
    except ImportError:
        logger.warning("SENTRY_DSN is set but sentry-sdk is not installed")
        return

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        release=settings.source_commit or None,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        send_default_pii=False,
        before_send=_scrub,
    )
    sentry_sdk.set_tag("service", service)
