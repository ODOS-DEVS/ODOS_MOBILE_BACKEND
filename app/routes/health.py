import hashlib
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.auth import get_optional_current_user
from app.core.cache import cache_is_enabled
from app.core.config import settings, settings_secret_is_live
from app.core.database import get_db
from app.core.redis_client import get_redis, redis_is_enabled, redis_last_error
from app.models import User

router = APIRouter(tags=["health"])
logger = logging.getLogger(__name__)


@router.get("/health")
def health_check():
    """Fast liveness probe for Render and admin warmup — must not block on Redis/DB."""
    commit = settings.source_commit.strip()
    return {
        "status": "ok",
        "rate_limit": "active" if settings.rate_limit_is_active else "disabled",
        "cache": "active" if settings.cache_is_active else "disabled",
        # Which code is this? Until these existed the only way to tell staging
        # from production was to compare the data they returned.
        "commit": commit[:7] if commit else "unknown",
        "branch": settings.coolify_branch.strip() or "unknown",
        # Whether this box can take a payment at all, and whether the
        # credentials are live ones.
        #
        # Booleans only -- no key, no base URL. Until this existed the only way
        # to find out that staging had no payment credentials was for a tester
        # to press Pay and read "temporarily unavailable", which reads as an
        # outage rather than a box that was never configured.
        # How this box takes money, if it can.
        #
        # `simulated` is reported before the rest because it is the state a
        # tester most needs to confirm: setting PAYMENTS_SIMULATED is how a
        # box with no gateway becomes testable, and Coolify has been known to
        # drop a saved variable without saying so. Checking here is how you
        # verify the change by its effect rather than by the form you typed
        # it into.
        "payments": (
            "live"
            if settings.kutanapay_is_live
            else "test"
            if settings.kutanapay_is_configured
            else "simulated"
            if settings.payments_are_simulated
            else "unconfigured"
        ),
    }


@router.get("/health/ready")
def ready_check(db: Session = Depends(get_db)):
    """For an outside monitor: 503 when people can't use ODOS, though the process is up."""
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        logger.exception("The database did not answer a readiness check")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "The database is not answering.") from None
    return {"status": "ready"}


@router.get("/health/services")
def services_health_check(db: Session = Depends(get_db)):
    payload = {
        "status": "ok",
        "rate_limit": "disabled",
        "cache": "disabled",
        "database": "unknown",
    }

    if redis_is_enabled() or cache_is_enabled():
        client = get_redis(force_reconnect=False)
        if client is not None:
            if redis_is_enabled():
                payload["rate_limit"] = "active"
            if cache_is_enabled():
                payload["cache"] = "active"
        else:
            if redis_is_enabled():
                payload["rate_limit"] = "unavailable"
            if cache_is_enabled():
                payload["cache"] = "unavailable"
            # Logged for operators, not returned — a connection-error string
            # can carry hostnames/credentials fragments and this endpoint is
            # intentionally unauthenticated (used for deploy/uptime checks).
            error = redis_last_error()
            if error:
                logger.warning("Redis health check failed: %s", error[:300])

    if not settings.cache_enabled:
        payload["cache"] = "disabled"

    try:
        db.execute(text("SELECT 1"))
        payload["database"] = "connected"
    except Exception as exc:
        payload["database"] = "unavailable"
        logger.warning("Database health check failed: %s", str(exc)[:300])

    return payload


def _secret_fingerprint(secret: str) -> str | None:
    """A short, non-reversible tag for a credential.

    Exists to answer one question after a deploy -- "is this environment on the
    live key or still on the test one?" -- without placing a real order to find
    out, and without putting any part of the key on an unauthenticated
    endpoint. Compare it against the same digest taken locally:

        printf %s "$KUTANAPAY_API_KEY" | shasum -a 256 | cut -c1-8

    Truncated to 8 hex characters. That is deliberately too short to attack and
    long enough to tell two keys apart.
    """
    cleaned = (secret or "").strip()
    if not cleaned:
        return None
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]


def _may_read_payment_config(db: Session, user: User | None) -> bool:
    """Full payment configuration is platform configuration: `settings.view`."""
    if user is None:
        return False
    from app.services.admin_rbac import has_permission

    return has_permission(db, user, "settings.view")


@router.get("/health/payments")
def payments_health_check(
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User | None, Depends(get_optional_current_user)],
):
    """Is this environment actually able to take and confirm a payment?

    Three things fail silently and this names all three. A missing API key
    makes checkout answer 503 and reads to a customer as "temporarily
    unavailable". A missing webhook secret still lets checkouts be created --
    `kutanapay_is_configured` does not require it -- but every callback is then
    rejected as unsigned, so money arrives and no order is ever activated. And
    a key left on the test value takes test money in production.

    Anonymous callers get the readiness booleans only (what
    `scripts/verify-local.sh` and a post-deploy check need). The configuration
    behind them -- provider base URL, which secrets are set, key and webhook
    fingerprints, Paystack mode, payouts switch -- is returned only to an
    administrator holding `settings.view` (SEC-004: it was public, which
    handed reconnaissance and a key-rotation oracle to anyone).

    No secret or any part of one is returned; see _secret_fingerprint.
    """
    readiness = {
        "collections_provider": "kutanapay",
        "kutanapay": {
            "ready_to_collect": settings.kutanapay_is_configured,
            "ready_to_confirm": bool((settings.kutanapay_webhook_secret or "").strip()),
        },
        # False while Paystack is on a test key, because a test-mode top-up
        # credits a real spendable balance. See wallet_topups_are_allowed.
        "wallet_topups_allowed": settings.wallet_topups_are_allowed,
    }
    if not _may_read_payment_config(db, current_user):
        return readiness

    readiness["kutanapay"].update(
        {
            "api_key_set": bool(settings.kutanapay_api_key.strip()),
            "api_key_fingerprint": _secret_fingerprint(settings.kutanapay_api_key),
            # Checkout creation does not need this; webhook verification does.
            # Without it a paid order stays pending until someone reopens the app.
            "webhook_secret_set": bool((settings.kutanapay_webhook_secret or "").strip()),
            "webhook_secret_fingerprint": _secret_fingerprint(
                settings.kutanapay_webhook_secret
            ),
            "base_url": settings.kutanapay_base_url,
            "currency": settings.kutanapay_currency,
        }
    )
    # Still live for wallet top-ups and every vendor payout, so its mode
    # matters even though it no longer collects order payments.
    readiness["paystack"] = {
        "secret_key_set": bool(settings.paystack_secret_key.strip()),
        "mode": _paystack_mode(settings.paystack_secret_key),
        "webhook_secret_set": bool(settings.paystack_webhook_secret.strip()),
        "payouts_enabled": settings.paystack_payouts_enabled,
        "currency": settings.paystack_currency,
    }
    return readiness


def _paystack_mode(secret_key: str) -> str:
    """Paystack states its mode in the key prefix, so report it directly.

    KutanaPay's keys carry no such marker, which is why that side of the
    response above reports a fingerprint instead. "live" defers to
    settings_secret_is_live so this display and the top-up gate can never
    disagree about what counts as live.
    """
    cleaned = (secret_key or "").strip()
    if not cleaned:
        return "unconfigured"
    if settings_secret_is_live(cleaned):
        return "live"
    if cleaned.startswith("sk_test_"):
        return "test"
    return "unrecognised"


@router.get("/db-health")
def database_health_check(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"database": "connected"}
