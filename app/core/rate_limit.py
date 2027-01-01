import hashlib
import logging
import re
import secrets
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request, status

from app.core.config import settings
from app.core.redis_client import get_redis, redis_is_enabled
from app.models import User

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateLimitRule:
    scope: str
    identifier: str
    limit: int
    window_seconds: int


def client_ip(request: Request) -> str:
    key = settings.site_proxy_key.strip()
    sent = request.headers.get("x-odos-site-key", "")
    visitor = request.headers.get("x-odos-client-ip", "").strip()
    if key and visitor and secrets.compare_digest(sent.encode(), key.encode()):
        return visitor

    forwarded = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
    if forwarded:
        # Whoever sends the request can write the start of this list; only what our
        # own proxies add to the end is true. Set TRUSTED_PROXY_HOPS to how many
        # there are and the caller can no longer pretend to be someone else.
        hops = settings.trusted_proxy_hops
        return forwarded[-min(hops, len(forwarded))] if hops else forwarded[0]

    if request.client and request.client.host:
        return request.client.host

    return "unknown"


def _redis_key(scope: str, identifier: str) -> str:
    normalized = identifier.strip().lower()
    if len(normalized) > 160:
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]
        normalized = digest
    safe = re.sub(r"[^a-z0-9@._:-]", "_", normalized)
    return f"rl:{scope}:{safe}"


def enforce_rate_limits(rules: list[RateLimitRule]) -> bool:
    """False when Redis couldn't answer, so nothing was limited."""
    if not rules:
        return True
    client = get_redis() if redis_is_enabled() else None
    if client is None:
        return False

    try:
        for rule in rules:
            if rule.limit <= 0 or rule.window_seconds <= 0:
                continue

            key = _redis_key(rule.scope, rule.identifier)
            count = client.incr(key)
            if count == 1:
                client.expire(key, rule.window_seconds)

            if count > rule.limit:
                retry_after = client.ttl(key)
                if retry_after is None or retry_after < 0:
                    # Counted, but the time limit was never set. It would shut this person out for good.
                    client.expire(key, rule.window_seconds)
                if retry_after is None or retry_after < 1:
                    retry_after = rule.window_seconds

                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=(
                        "Too many requests. Please wait before trying again."
                    ),
                    headers={"Retry-After": str(retry_after)},
                )
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Rate limit could not use Redis: %s", exc)
        return False
    return True


# In-process fallback limiter, for when Redis is absent or doesn't answer. An
# outage must not leave six-digit codes open to unlimited guesses.
# NOTE: this state is per-process, so it does not coordinate across multiple
# worker processes the way the Redis-backed limiter above does. It exists purely
# as a better-than-nothing safety net, not a replacement for configuring Redis.
_memory_hits: dict[str, list[float]] = {}
_MEMORY_KEYS_MAX = 50_000


def _memory_key(rule: RateLimitRule) -> str:
    return f"{rule.scope}:{rule.identifier.strip().lower()}"


def _enforce_in_memory(rule: RateLimitRule) -> None:
    if rule.limit <= 0 or rule.window_seconds <= 0:
        return

    now = time.monotonic()
    if len(_memory_hits) > _MEMORY_KEYS_MAX:
        _memory_hits.clear()
    key = _memory_key(rule)
    window_start = now - rule.window_seconds
    hits = [ts for ts in _memory_hits.get(key, []) if ts > window_start]

    if len(hits) >= rule.limit:
        retry_after = int(rule.window_seconds - (now - hits[0])) + 1
        _memory_hits[key] = hits
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Please wait before trying again.",
            headers={"Retry-After": str(max(retry_after, 1))},
        )

    hits.append(now)
    _memory_hits[key] = hits


def refuse_if_used_up(rule: RateLimitRule) -> None:
    """Refuse when a limit has been reached, without counting this request."""
    client = get_redis() if redis_is_enabled() else None
    try:
        used = int(client.get(_redis_key(rule.scope, rule.identifier)) or 0) if client else None
    except Exception as exc:
        logger.warning("Rate limit could not use Redis: %s", exc)
        used = None
    if used is None:
        since = time.monotonic() - rule.window_seconds
        used = sum(at > since for at in _memory_hits.get(_memory_key(rule), []))
    if used >= rule.limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Please wait before trying again.",
            headers={"Retry-After": str(rule.window_seconds)},
        )


def enforce_rate_limits_with_memory_fallback(rules: list[RateLimitRule]) -> None:
    """Same as enforce_rate_limits, but falls back to an in-process limiter
    instead of silently skipping when Redis isn't configured/reachable."""
    if not rules:
        return
    if enforce_rate_limits(rules):
        return

    for rule in rules:
        _enforce_in_memory(rule)


# Mobile networks and shop wifi put many people behind one address, so the limits
# per address leave room for a crowd. The ones per email or user stay tight: they
# are what stops someone guessing a password or a code.
def limit_signup(request: Request) -> None:
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule(
                scope="auth:signup:ip",
                identifier=client_ip(request),
                limit=20,
                window_seconds=3600,
            )
        ]
    )


def limit_login(request: Request, email: str) -> None:
    ip = client_ip(request)
    email_key = email.strip().lower()
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("auth:login:ip", ip, 60, 900),
            RateLimitRule("auth:login:email", email_key, 10, 900),
        ]
    )


def limit_google_auth(request: Request) -> None:
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule(
                scope="auth:google:ip",
                identifier=client_ip(request),
                limit=20,
                window_seconds=900,
            )
        ]
    )


def limit_apple_auth(request: Request) -> None:
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule(
                scope="auth:apple:ip",
                identifier=client_ip(request),
                limit=20,
                window_seconds=900,
            )
        ]
    )


def limit_forgot_password(request: Request, email: str) -> None:
    ip = client_ip(request)
    email_key = email.strip().lower()
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("auth:forgot-password:ip", ip, 20, 3600),
            RateLimitRule("auth:forgot-password:email", email_key, 3, 3600),
        ]
    )


def limit_verify_reset_code(request: Request, email: str) -> None:
    ip = client_ip(request)
    email_key = email.strip().lower()
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("auth:verify-reset:ip", ip, 40, 900),
            RateLimitRule("auth:verify-reset:email", email_key, 5, 900),
        ]
    )


def limit_verify_email_by_email(request: Request, email: str) -> None:
    """For the unauthenticated confirm step.

    The authenticated limiter keys on the user, which an account that cannot
    sign in does not have. Same shape and the same numbers as the reset-code
    limiter next door, because it guards the same thing: a six-digit secret
    that someone could otherwise sit and guess.
    """
    ip = client_ip(request)
    email_key = email.strip().lower()
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("auth:verify-email-confirm:ip", ip, 40, 900),
            RateLimitRule("auth:verify-email-confirm:email", email_key, 5, 900),
        ]
    )


def limit_resend_email_verification_by_email(request: Request, email: str) -> None:
    """Stricter than the confirm limiter: each call sends real mail."""
    ip = client_ip(request)
    email_key = email.strip().lower()
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("auth:resend-email-public:ip", ip, 20, 900),
            RateLimitRule("auth:resend-email-public:email", email_key, 3, 900),
        ]
    )


def limit_reset_password(request: Request) -> None:
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule(
                scope="auth:reset-password:ip",
                identifier=client_ip(request),
                limit=10,
                window_seconds=3600,
            )
        ]
    )


def limit_verify_email(user: User) -> None:
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule(
                scope="auth:verify-email:user",
                identifier=str(user.id),
                limit=5,
                window_seconds=900,
            )
        ]
    )


def limit_resend_email_verification(user: User) -> None:
    user_id = str(user.id)
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("auth:resend-email:user:minute", user_id, 1, 60),
            RateLimitRule("auth:resend-email:user:day", user_id, 5, 86400),
        ]
    )


def limit_send_phone_code(user: User, phone_number: str) -> None:
    user_id = str(user.id)
    phone_key = phone_number.strip()
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("auth:phone-send:user:minute", user_id, 3, 60),
            RateLimitRule("auth:phone-send:user:day", user_id, 5, 86400),
            RateLimitRule("auth:phone-send:phone:day", phone_key, 5, 86400),
        ]
    )


def limit_account_deletion(user: User) -> None:
    """The account's password is asked here, so it must not be a place to guess it."""
    enforce_rate_limits_with_memory_fallback(
        [RateLimitRule("account:delete:user", str(user.id), 5, 900)]
    )


def limit_verify_phone(user: User) -> None:
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule(
                scope="auth:verify-phone:user",
                identifier=str(user.id),
                limit=5,
                window_seconds=900,
            )
        ]
    )


def limit_payment_checkout(user: User) -> None:
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule(
                scope="payments:checkout:user",
                identifier=str(user.id),
                limit=10,
                window_seconds=3600,
            )
        ]
    )


def limit_wallet_topup_checkout(user: User) -> None:
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule(
                scope="wallet:topup-checkout:user",
                identifier=str(user.id),
                limit=10,
                window_seconds=3600,
            )
        ]
    )


def limit_wallet_checkout(user: User) -> None:
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule(
                scope="wallet:checkout:user",
                identifier=str(user.id),
                limit=20,
                window_seconds=3600,
            )
        ]
    )


def limit_assistant_chat(request: Request, user: User | None, *, costs_money: bool) -> None:
    """Tight when a paid AI service writes the answer. Our own answers only need protecting from a flood."""
    who, identifier = ("user", str(user.id)) if user else ("ip", client_ip(request))
    if costs_money:
        rule = RateLimitRule(f"assistant:chat:{who}", identifier, 40 if user else 20, 3600)
    else:
        # A guest is counted by address, which a whole mobile network or shop wifi can share.
        rule = RateLimitRule(f"assistant:own:{who}", identifier, 60 if user else 200, 600)
    enforce_rate_limits_with_memory_fallback([rule])


def limit_assistant_probe(request: Request) -> None:
    """Each check asks the paid AI service a question."""
    enforce_rate_limits_with_memory_fallback(
        [RateLimitRule("assistant:probe:ip", client_ip(request), 6, 3600)]
    )


def limit_document_upload(user: User) -> None:
    """Rider documents: five kinds, and room to retake each several times."""
    enforce_rate_limits_with_memory_fallback(
        [RateLimitRule("courier:documents:user", str(user.id), 30, 3600)]
    )


def limit_voucher_code(user: User) -> None:
    """Room for typing mistakes, none for guessing codes."""
    enforce_rate_limits_with_memory_fallback(
        [RateLimitRule("vouchers:code:user", str(user.id), 30, 3600)]
    )


def _wrong_voucher_codes(user: User) -> RateLimitRule:
    return RateLimitRule("vouchers:wrong-code:user", str(user.id), 60, 3600)


def limit_wrong_voucher_code(user: User) -> None:
    """The cart prices a typed code again on every change, so only codes that don't exist count."""
    enforce_rate_limits_with_memory_fallback([_wrong_voucher_codes(user)])


def refuse_after_wrong_voucher_codes(user: User) -> None:
    """Once the wrong codes are used up, right ones are refused as well."""
    refuse_if_used_up(_wrong_voucher_codes(user))


def limit_voucher_gift(user: User) -> None:
    """The answer says whether an email address has an account."""
    enforce_rate_limits_with_memory_fallback(
        [RateLimitRule("vouchers:gift:user", str(user.id), 30, 3600)]
    )


def limit_profile_photo(user: User) -> None:
    enforce_rate_limits_with_memory_fallback(
        [RateLimitRule("auth:photo:user", str(user.id), 20, 3600)]
    )


def limit_chat_message(user: User) -> None:
    """How fast one account may post into chat threads.

    Chat was the one write path with no ceiling at all: 25 messages sent
    concurrently were all accepted, so a single account could flood a vendor's
    inbox -- or a vendor a shopper's -- at whatever rate it could open
    connections.

    Two windows, both set well above how fast a person actually talks. A burst
    of 20 in a minute covers a rapid back-and-forth and someone sending several
    short lines in a row; 400 an hour covers a support agent working a queue all
    day. Neither is reachable by typing, and both stop a script.

    Per account rather than per thread on purpose: the harm is one sender
    flooding, and a per-thread limit would just be worked around by spreading
    the same volume across threads.
    """
    user_id = str(user.id)
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("chat:message:user:minute", user_id, 20, 60),
            RateLimitRule("chat:message:user:hour", user_id, 400, 3600),
        ]
    )


def limit_report(user: User) -> None:
    """Reports land in front of a person, so one account can't fill the queue."""
    user_id = str(user.id)
    enforce_rate_limits_with_memory_fallback(
        [
            RateLimitRule("safety:report:user:hour", user_id, 15, 3600),
            RateLimitRule("safety:report:user:day", user_id, 40, 86400),
        ]
    )


def limit_block(user: User) -> None:
    enforce_rate_limits_with_memory_fallback(
        [RateLimitRule("safety:block:user:hour", str(user.id), 40, 3600)]
    )


def limit_resource_suggestion(request: Request, user: User | None) -> None:
    """How often one person may suggest a Resources topic.

    Open to signed-out visitors on purpose (a person deciding whether to join
    Odos is exactly who has unanswered questions), so the ceiling is per
    account when there is one and per address otherwise. Five an hour
    is generous for a person; it stops a script filling the admin's queue.
    The address is hashed into the key, never stored with the suggestion.
    """
    if user is not None:
        identifier = f"user:{user.id}"
    else:
        identifier = "ip:" + hashlib.sha256(client_ip(request).encode("utf-8")).hexdigest()[:32]
    enforce_rate_limits_with_memory_fallback(
        [RateLimitRule("resources:suggestion:hour", identifier, 5, 3600)]
    )
