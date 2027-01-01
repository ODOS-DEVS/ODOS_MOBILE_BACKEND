import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import bcrypt
import jwt

from app.core.config import settings


def hash_password(password: str) -> str:
    password_bytes = password.encode("utf-8")
    hashed_password = bcrypt.hashpw(password_bytes, bcrypt.gensalt())
    return hashed_password.decode("utf-8")


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(
        plain_password.encode("utf-8"),
        hashed_password.encode("utf-8"),
    )


def create_access_token(subject: str, *, token_version: int = 0) -> str:
    return create_signed_token(
        subject=subject,
        expires_in_minutes=settings.access_token_expire_minutes,
        extra_claims={
            "typ": "access",
            "tv": int(token_version),
            "jti": uuid.uuid4().hex,
        },
    )


def session_key(payload: dict) -> str:
    """Which sign-in a token belongs to, for ending it.

    Taken from what the token says, not from its text: the last character of a
    signature can be changed without breaking it, so a fingerprint of the text
    would let a signed-out token back in. Tokens from before `jti` are known by
    who they are for and when they were made.
    """
    issued = payload.get("jti")
    if issued:
        return str(issued)[:64]
    return hashlib.sha256(
        f"{payload.get('sub')}:{payload.get('iat')}:{payload.get('exp')}".encode()
    ).hexdigest()


def create_signed_token(
    *,
    subject: str,
    expires_in_minutes: int,
    extra_claims: dict | None = None,
) -> str:
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=expires_in_minutes)
    payload = {
        "sub": subject,
        "iat": now,
        "exp": expires_at,
    }
    if extra_claims:
        payload.update(extra_claims)

    return jwt.encode(
        payload,
        settings.secret_key,
        algorithm=settings.jwt_algorithm,
    )


def create_password_reset_token(subject: str, email: str, token_version: int) -> str:
    """A short-lived token that spends itself the moment it is used.

    `tv` carries the account's `token_version` at the time of issue. Completing
    a reset increments that counter, so the token stops matching and cannot be
    replayed -- which it could before, since signature, purpose and subject all
    stay valid for the full fifteen minutes however many times the token is
    submitted.

    Using the existing counter rather than a new "consumed" column means any
    other event that invalidates sessions also invalidates a reset in flight,
    which is the behaviour you would want anyway.
    """
    return create_signed_token(
        subject=subject,
        expires_in_minutes=settings.password_reset_token_expire_minutes,
        extra_claims={
            "purpose": "password_reset",
            "typ": "password_reset",
            "email": email.lower(),
            "tv": int(token_version),
        },
    )


def decode_access_token(token: str, *, allow_expired: bool = False) -> dict:
    return jwt.decode(
        token,
        settings.secret_key,
        algorithms=[settings.jwt_algorithm],
        options={"verify_exp": not allow_expired},
    )
