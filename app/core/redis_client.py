import contextlib
import logging
import ssl
import threading
import time
from typing import TYPE_CHECKING

import certifi

from app.core.config import settings

if TYPE_CHECKING:
    import redis

logger = logging.getLogger(__name__)

_redis_client: "redis.Redis | None" = None
_last_redis_error: str | None = None

# Redis only makes things faster and shares limits between workers, so a request
# must never queue behind it. After a failure it is left alone for a while, one
# caller at a time tries again, and everyone else carries on without it.
RETRY_AFTER_SECONDS = 30
PING_EVERY_SECONDS = 15
TIMEOUT_SECONDS = 2

_connecting = threading.Lock()
_retry_at = 0.0
_ping_at = 0.0


def redis_is_configured() -> bool:
    return bool(settings.redis_url.strip())


def redis_is_enabled() -> bool:
    return settings.rate_limit_enabled and redis_is_configured()


def redis_should_connect() -> bool:
    if not redis_is_configured():
        return False
    if settings.rate_limit_enabled:
        return True
    return settings.cache_enabled


def _build_redis_client():
    import redis

    connection_kwargs = {
        "decode_responses": True,
        "socket_connect_timeout": TIMEOUT_SECONDS,
        "socket_timeout": TIMEOUT_SECONDS,
    }

    if settings.redis_url.startswith("rediss://"):
        connection_kwargs["ssl_cert_reqs"] = ssl.CERT_REQUIRED
        connection_kwargs["ssl_ca_certs"] = certifi.where()

    client = redis.Redis.from_url(settings.redis_url, **connection_kwargs)
    client.ping()
    return client


def get_redis(*, force_reconnect: bool = False):
    global _redis_client, _last_redis_error, _ping_at, _retry_at

    if not redis_should_connect():
        return None

    now = time.monotonic()
    client = _redis_client
    if client is not None and not force_reconnect and now < _ping_at:
        return client
    if client is None and not force_reconnect and now < _retry_at:
        return None
    if not _connecting.acquire(blocking=False):
        return client

    try:
        if client is not None and not force_reconnect:
            client.ping()
        else:
            client = _build_redis_client()
            logger.info("Redis connected.")
        _redis_client = client
        _last_redis_error = None
        _ping_at = time.monotonic() + PING_EVERY_SECONDS
        return client
    except Exception as exc:
        _redis_client = None
        _last_redis_error = str(exc)
        _retry_at = time.monotonic() + RETRY_AFTER_SECONDS
        logger.warning("Redis is unavailable, trying again in %s s: %s", RETRY_AFTER_SECONDS, exc)
        return None
    finally:
        _connecting.release()


def redis_last_error() -> str | None:
    return _last_redis_error


def close_redis() -> None:
    global _redis_client, _last_redis_error, _ping_at, _retry_at

    if _redis_client is not None:
        with contextlib.suppress(Exception):
            _redis_client.close()

    _redis_client = None
    _last_redis_error = None
    _ping_at = _retry_at = 0.0
