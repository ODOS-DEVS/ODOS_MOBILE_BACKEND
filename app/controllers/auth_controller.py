import hashlib
import logging
import secrets
import time
from datetime import UTC, datetime, timedelta

from fastapi import BackgroundTasks, HTTPException, Request, UploadFile, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.controllers.notification_controller import create_notification_event
from app.core.apple_auth import apple_email_is_verified, verify_apple_identity_token
from app.core.auth import raise_account_blocked
from app.core.config import settings
from app.core.event_types import (
    USER_APPLE_AUTH,
    USER_GOOGLE_AUTH,
    USER_LOGIN,
    USER_LOGIN_FAILED,
    USER_SIGNUP,
)
from app.core.google_auth import verify_google_identity_token
from app.core.person_name import clean_person_name
from app.core.phone import normalize_ghana_phone
from app.core.security import (
    create_access_token,
    create_password_reset_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from app.helpers.event_context import request_ip, request_user_agent
from app.models import AuthProvider, User, UserAuthAccount, UserRole
from app.schemas.user import (
    AppleAuthRequest,
    AuthToken,
    ConfirmEmailVerificationRequest,
    ForgotPasswordRequest,
    GoogleAuthRequest,
    MessageResponse,
    PasswordResetTokenResponse,
    ResendEmailVerificationRequest,
    ResetPasswordRequest,
    SendPhoneVerificationRequest,
    UserCreate,
    UserLogin,
    UserUpdate,
    VerifyEmailRequest,
    VerifyPasswordResetCodeRequest,
    VerifyPhoneRequest,
)
from app.services.arkesel_service import ArkeselSmsError
from app.services.arkesel_service import verify_otp as verify_arkesel_otp
from app.services.email_service import (
    send_email_verification_code,
    send_email_verified_success,
    send_password_changed_success,
    send_password_reset_code,
)
from app.services.event_log_service import record_anonymous_security_event, record_user_event
from app.services.media_service import (
    import_avatar_from_url,
    is_google_avatar_url,
    is_managed_avatar_url,
    normalize_remote_avatar_url,
    save_image_upload,
)
from app.services.phone_verification_service import (
    is_phone_verified_for_user,
    list_verified_phones,
    record_verified_phone,
)
from app.services.profile_photo_service import PROFILE_PHOTO_FOLDER, remove_profile_photo
from app.services.realtime_service import realtime_manager
from app.services.sms_service import send_phone_verification_code

logger = logging.getLogger(__name__)
EMAIL_VERIFICATION_CODE_LENGTH = 6
# Minimum gap between two OTP/reset-code sends to the same channel — the mobile UI has
# no cooldown of its own today, so a fast double-tap (or a script) could otherwise spam
# email/SMS sends with no server-side limit at all.
OTP_RESEND_COOLDOWN_SECONDS = 45


def _enforce_resend_cooldown(sent_at: datetime | None) -> None:
    if not sent_at:
        return

    sent_at_utc = sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=UTC)
    elapsed_seconds = (datetime.now(UTC) - sent_at_utc).total_seconds()
    if elapsed_seconds >= OTP_RESEND_COOLDOWN_SECONDS:
        return

    retry_after = int(OTP_RESEND_COOLDOWN_SECONDS - elapsed_seconds) + 1
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=f"Please wait {retry_after}s before requesting another code.",
        headers={"Retry-After": str(retry_after)},
    )


class EmailUnverifiedError(HTTPException):
    """Correct credentials, but the account has not confirmed its email.

    Deliberately distinct from a failed login: the password was right, so the
    client should send them to verification rather than back to the password
    box. Carries `code` so that decision does not depend on the wording.
    """

    code = "email_unverified"

    def __init__(self) -> None:
        super().__init__(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Verify your email address to finish setting up your ODOS account.",
        )


def _generate_email_verification_code() -> str:
    return f"{secrets.randbelow(10**EMAIL_VERIFICATION_CODE_LENGTH):0{EMAIL_VERIFICATION_CODE_LENGTH}d}"


def _hash_email_verification_code(email: str, code: str) -> str:
    return hashlib.sha256(
        f"{settings.secret_key}:{email.lower()}:{code}".encode()
    ).hexdigest()


def _set_email_verification_code(user: User) -> str:
    code = _generate_email_verification_code()
    user.email_verification_code_hash = _hash_email_verification_code(user.email, code)
    user.email_verification_expires_at = datetime.now(UTC) + timedelta(
        minutes=settings.email_verification_code_expire_minutes
    )
    user.email_verification_sent_at = datetime.now(UTC)
    return code


def _clear_email_verification_code(user: User) -> None:
    user.email_verification_code_hash = None
    user.email_verification_expires_at = None
    user.email_verification_sent_at = None


def _set_password_reset_code(user: User) -> str:
    code = _generate_email_verification_code()
    user.password_reset_code_hash = _hash_email_verification_code(user.email, code)
    user.password_reset_expires_at = datetime.now(UTC) + timedelta(
        minutes=settings.password_reset_code_expire_minutes
    )
    user.password_reset_sent_at = datetime.now(UTC)
    return code


def _clear_password_reset_code(user: User) -> None:
    user.password_reset_code_hash = None
    user.password_reset_expires_at = None
    user.password_reset_sent_at = None


def _hash_phone_verification_code(phone_number: str, code: str) -> str:
    return hashlib.sha256(
        f"{settings.secret_key}:{phone_number}:{code}".encode()
    ).hexdigest()


def _set_phone_verification_pending(user: User, phone_number: str) -> None:
    user.phone_verification_code_hash = None
    user.phone_verification_expires_at = datetime.now(UTC) + timedelta(
        minutes=settings.phone_verification_code_expire_minutes
    )
    user.phone_verification_sent_at = datetime.now(UTC)
    user.phone_verification_phone = phone_number


def _set_phone_verification_code(user: User, phone_number: str) -> str:
    code = _generate_email_verification_code()
    user.phone_verification_code_hash = _hash_phone_verification_code(phone_number, code)
    user.phone_verification_expires_at = datetime.now(UTC) + timedelta(
        minutes=settings.phone_verification_code_expire_minutes
    )
    user.phone_verification_sent_at = datetime.now(UTC)
    user.phone_verification_phone = phone_number
    return code


def _clear_phone_verification_code(user: User) -> None:
    user.phone_verification_code_hash = None
    user.phone_verification_expires_at = None
    user.phone_verification_sent_at = None
    user.phone_verification_phone = None


def _dispatch_email_verification_code(
    *,
    user: User,
    code: str,
    strict: bool,
) -> None:
    try:
        send_email_verification_code(
            to_email=user.email,
            to_name=user.full_name,
            code=code,
        )
    except Exception as exc:
        logger.exception("Failed to send verification email to %s", user.email)
        if strict:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="We couldn't send the verification email right now. Please try again.",
            ) from exc


def _mail_code_after_the_answer(background: BackgroundTasks, send, *, user: User, code: str) -> None:
    """For the forms that take only an address. Sending first would make them
    slower, or fail, for an address that has an account, and so give it away."""
    to_email, to_name = user.email, user.full_name

    def deliver() -> None:
        try:
            send(to_email=to_email, to_name=to_name, code=code)
        except Exception:
            logger.exception("Failed to send a code to %s", to_email)

    background.add_task(deliver)


def _dispatch_email_verified_success(user: User) -> None:
    try:
        send_email_verified_success(
            to_email=user.email,
            to_name=user.full_name,
        )
    except Exception:
        logger.exception(
            "Failed to send email verification success email to %s", user.email
        )


def _dispatch_password_changed_success(user: User) -> None:
    try:
        send_password_changed_success(
            to_email=user.email,
            to_name=user.full_name,
        )
    except Exception:
        logger.exception(
            "Failed to send password changed confirmation email to %s", user.email
        )


def _phone_holder(db: Session, phone_number: str, *, besides: User | None = None) -> User | None:
    """Whose profile a number is on. Older rows may hold it with the country code."""
    written = (phone_number, f"+233{phone_number[1:]}", f"233{phone_number[1:]}")
    query = select(User).where(User.phone_number.in_(written)).order_by(User.phone_verified.desc())
    if besides is not None:
        query = query.where(User.id != besides.id)
    return db.scalars(query).first()


def signup_user(
    db: Session,
    user_data: UserCreate,
    request: Request | None = None,
) -> User:
    email = user_data.email.lower()
    phone_number = user_data.phone_number

    existing_user = db.scalar(select(User).where(User.email == email))
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this email already exists.",
        )

    if phone_number:
        existing_phone = _phone_holder(db, phone_number)
        if existing_phone and existing_phone.phone_verified:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A user with this phone number already exists.",
            )
        if existing_phone:
            # Typed at someone else's sign-up and never proven. It goes to whoever
            # confirms it by text, so this account starts without it.
            phone_number = None

    user = User(
        full_name=user_data.full_name,
        email=email,
        phone_number=phone_number,
        hashed_password=hash_password(user_data.password),
    )

    try:
        db.add(user)
        db.commit()
        db.refresh(user)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with these details already exists.",
        ) from None

    code = _set_email_verification_code(user)
    create_notification_event(
        db,
        user,
        kind="account_ready",
        title="Your account is ready",
        body="You can now browse, place orders, and manage everything from your profile.",
        icon="person-outline",
        accent="neutral",
        action_label="Open profile",
        route_type="profile",
        route_target_id=str(user.id),
    )
    db.commit()
    db.refresh(user)
    _dispatch_email_verification_code(user=user, code=code, strict=False)

    record_user_event(
        db,
        user_id=str(user.id),
        event_type=USER_SIGNUP,
        action="user.signup",
        entity_type="user",
        entity_id=str(user.id),
        metadata={"email": user.email, "role": user.role.value},
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )

    return user


_LOGIN_MAX_ATTEMPTS = 5
_LOGIN_ATTEMPT_WINDOW_SECONDS = 15 * 60
_LOGIN_LOCKOUT_SECONDS = 15 * 60

#: More addresses than this in one window is not people mistyping. Then the ones
#: furthest from a lock are dropped first, and a running lock is never dropped.
_LOGIN_MAX_TRACKED = 10_000

_unknown_account_hash: str | None = None


def _spend_password_check(password: str) -> None:
    """The time a real check takes, so a quick refusal doesn't say there is no account."""
    global _unknown_account_hash
    if _unknown_account_hash is None:
        _unknown_account_hash = hash_password(secrets.token_hex(16))
    verify_password(password, _unknown_account_hash)


# In-memory only — the login endpoint had zero brute-force protection (unlimited
# password guessing). This resets on restart/redeploy and doesn't share state across
# multiple server instances, but closes the actual risk for a single-instance deploy.
# Revisit with a DB- or Redis-backed store if this ever scales horizontally.
_login_attempt_state: dict[str, dict[str, float]] = {}


def _check_login_lockout(email: str) -> None:
    state = _login_attempt_state.get(email)
    if not state:
        return
    locked_until = state.get("locked_until", 0)
    now = time.time()
    if locked_until and now < locked_until:
        retry_after = int(locked_until - now) + 1
        minutes = max(1, retry_after // 60)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                "Too many failed sign-in attempts. Try again in "
                f"{minutes} minute{'' if minutes == 1 else 's'}, or reset your password."
            ),
            headers={"Retry-After": str(retry_after)},
        )


def _register_failed_login(email: str) -> None:
    now = time.time()
    state = _login_attempt_state.get(email)
    if not state or now - state.get("window_started_at", 0) > _LOGIN_ATTEMPT_WINDOW_SECONDS:
        state = {"count": 0, "window_started_at": now, "locked_until": 0}
    state["count"] += 1
    if state["count"] >= _LOGIN_MAX_ATTEMPTS:
        state["locked_until"] = now + _LOGIN_LOCKOUT_SECONDS
    _login_attempt_state[email] = state
    if len(_login_attempt_state) > _LOGIN_MAX_TRACKED:
        _forget_old_login_attempts(now)


def _forget_old_login_attempts(now: float) -> None:
    """Any address can be typed at the login form, so what is remembered is kept bounded."""
    for email, state in list(_login_attempt_state.items()):
        if state["locked_until"] <= now and now - state["window_started_at"] > _LOGIN_ATTEMPT_WINDOW_SECONDS:
            _login_attempt_state.pop(email, None)
    # Down to nine tenths, so a full record is not sorted again at every try.
    spare = len(_login_attempt_state) - _LOGIN_MAX_TRACKED * 9 // 10
    if spare > 0:
        unlocked = [item for item in list(_login_attempt_state.items()) if item[1]["locked_until"] <= now]
        unlocked.sort(key=lambda item: (item[1]["count"], item[1]["window_started_at"]))
        for email, _ in unlocked[:spare]:
            _login_attempt_state.pop(email, None)


def _clear_login_attempts(email: str) -> None:
    _login_attempt_state.pop(email, None)


def login_user(
    db: Session,
    credentials: UserLogin,
    request: Request | None = None,
) -> AuthToken:
    email = credentials.email.lower()
    _check_login_lockout(email)
    user = db.scalar(select(User).where(User.email == email))

    if not user:
        _spend_password_check(credentials.password)
        _register_failed_login(email)
        record_anonymous_security_event(
            db,
            event_type=USER_LOGIN_FAILED,
            action="user.login_failed",
            metadata={"email": email, "reason": "unknown_email"},
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.hashed_password:
        providers = set(
            db.scalars(select(UserAuthAccount.provider).where(UserAuthAccount.user_id == user.id))
        )
        name = "Apple" if providers == {AuthProvider.APPLE} else "Google"
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"This account uses {name} sign-in. Please continue with {name}.",
        )

    if not verify_password(credentials.password, user.hashed_password):
        _register_failed_login(email)
        record_anonymous_security_event(
            db,
            event_type=USER_LOGIN_FAILED,
            action="user.login_failed",
            metadata={"email": email, "reason": "invalid_password"},
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise_account_blocked()

    # Email verification, enforced per account. Applies to anyone who signed
    # up after this shipped; everyone who was already here is grandfathered,
    # because locking out existing shoppers to enforce a rule introduced after
    # they joined would punish them for our omission.
    #
    # The credentials were correct, so the lockout counter is cleared first --
    # an unverified account is not a failed login attempt, and counting it as
    # one would let someone lock a real account out by guessing right.
    if user.email_verification_required and not user.is_verified:
        _clear_login_attempts(email)
        # A fresh code, so the next screen has something to act on rather than
        # telling them to find an email that may be days old.
        #
        # `strict=False`: if the mail provider is down, they still get the
        # 403 telling them what is wrong and a Resend button to try again. A
        # send failure here must not turn "verify your email" into "login is
        # broken".
        code = _set_email_verification_code(user)
        db.commit()
        db.refresh(user)
        _dispatch_email_verification_code(user=user, code=code, strict=False)
        # `code` rather than a custom header: the API already has this
        # convention (see DeliveryError) and the error handler in main.py
        # already serializes it, so a client branches on a stable string in
        # the body instead of string-matching the message or needing the
        # header allow-listed through CORS.
        raise EmailUnverifiedError()

    _clear_login_attempts(email)

    login_event_type = USER_LOGIN
    if user.role == UserRole.ADMIN:
        login_event_type = USER_LOGIN

    return build_auth_token(
        db,
        user,
        request=request,
        login_event_type=login_event_type,
        login_method="password",
    )


def _resolve_google_picture_url(
    *,
    token_picture: str | None,
    fallback_picture: str | None,
) -> str | None:
    token_normalized = normalize_remote_avatar_url(
        token_picture if isinstance(token_picture, str) else None
    )
    if token_normalized:
        return token_normalized

    fallback_normalized = normalize_remote_avatar_url(
        fallback_picture if isinstance(fallback_picture, str) else None
    )
    if fallback_normalized and "googleusercontent.com" in fallback_normalized:
        return fallback_normalized

    return None


def _should_replace_avatar_with_google(user: User) -> bool:
    current = (user.avatar_url or "").strip()
    if not current:
        return True
    if is_google_avatar_url(current):
        return True
    if is_managed_avatar_url(current):
        return False
    return False


def _apply_google_avatar(user: User, picture_url: str | None) -> None:
    if not picture_url or not _should_replace_avatar_with_google(user):
        return

    imported = import_avatar_from_url(picture_url)
    if not imported:
        return

    if user.avatar_url != imported:
        user.avatar_url = imported


def google_auth_user(
    db: Session,
    payload: GoogleAuthRequest,
    request: Request | None = None,
) -> AuthToken:
    try:
        google_payload = verify_google_identity_token(payload.id_token)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    google_sub = google_payload.get("sub")
    email = google_payload.get("email")
    email_verified = bool(google_payload.get("email_verified"))
    full_name = clean_person_name(google_payload.get("name") or "") or (
        email.split("@")[0] if email else "Google User"
    )
    avatar_url = _resolve_google_picture_url(
        token_picture=google_payload.get("picture"),
        fallback_picture=payload.picture_url,
    )

    if not google_sub or not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google token is missing required identity fields.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    linked_account = db.scalar(
        select(UserAuthAccount).where(
            UserAuthAccount.provider == AuthProvider.GOOGLE,
            UserAuthAccount.provider_user_id == google_sub,
        )
    )
    if linked_account:
        user = linked_account.user
        if not user.is_active:
            raise_account_blocked()
        _apply_google_avatar(user, avatar_url)
        return build_auth_token(
            db,
            user,
            request=request,
            login_event_type=USER_GOOGLE_AUTH,
            login_method="google",
        )

    # For a new account too: it would sit on the address of someone else.
    if not email_verified:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google account email is not verified.",
        )

    normalized_email = email.lower()
    user = db.scalar(select(User).where(User.email == normalized_email))
    is_new_user = user is None

    if user:
        if not user.is_active:
            raise_account_blocked()
        # Prevent takeover of unverified email/password accounts via Google.
        if not user.is_verified:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "An account with this email already exists but is not verified. "
                    "Sign in with your password and verify your email first."
                ),
            )
        _apply_google_avatar(user, avatar_url)
    else:
        imported_avatar = import_avatar_from_url(avatar_url) if avatar_url else None
        user = User(
            full_name=full_name,
            email=normalized_email,
            hashed_password=None,
            avatar_url=imported_avatar,
            is_verified=email_verified,
        )
        db.add(user)
        db.flush()

    auth_account = UserAuthAccount(
        user_id=user.id,
        provider=AuthProvider.GOOGLE,
        provider_user_id=google_sub,
        provider_email=normalized_email,
    )
    db.add(auth_account)
    db.commit()
    db.refresh(user)

    if is_new_user:
        record_user_event(
            db,
            user_id=str(user.id),
            event_type=USER_SIGNUP,
            action="user.signup",
            entity_type="user",
            entity_id=str(user.id),
            metadata={"email": user.email, "provider": "google"},
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )

    return build_auth_token(
        db,
        user,
        request=request,
        login_event_type=USER_GOOGLE_AUTH,
        login_method="google",
    )


def apple_auth_user(
    db: Session,
    payload: AppleAuthRequest,
    request: Request | None = None,
) -> AuthToken:
    """Sign in (or sign up) with a verified Apple identity token.

    Apple differs from Google in a way that shapes this whole function: the
    email and the name are returned ONLY on the user's first authorization
    for this app, and never again — not after a reinstall, not ever. So the
    stable `sub` is the identity, and a returning user is matched on it
    alone. Anything that insisted on an email would work in testing and then
    fail for every real returning user.
    """
    try:
        apple_payload = verify_apple_identity_token(payload.identity_token)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(exc),
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    apple_sub = apple_payload.get("sub")
    email = (apple_payload.get("email") or "").strip().lower() or None
    email_verified = apple_email_is_verified(apple_payload)

    # Already linked: the only path a returning Apple user takes, and the
    # reason this lookup must come before any email handling.
    linked_account = db.scalar(
        select(UserAuthAccount).where(
            UserAuthAccount.provider == AuthProvider.APPLE,
            UserAuthAccount.provider_user_id == apple_sub,
        )
    )
    if linked_account:
        user = linked_account.user
        if not user.is_active:
            raise_account_blocked()
        return build_auth_token(
            db,
            user,
            request=request,
            login_event_type=USER_APPLE_AUTH,
            login_method="apple",
        )

    # First time for this Apple id. Without an email there is nothing to
    # create an account from and nothing to match an existing one against.
    if not email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Apple didn't share an email for this sign-in. In Settings, "
                "remove ODOS under your Apple ID's sign-in list and try again."
            ),
        )

    if not email_verified:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That Apple account's email is not verified.",
        )

    user = db.scalar(select(User).where(User.email == email))
    is_new_user = user is None

    if user:
        if not user.is_active:
            raise_account_blocked()
        # Same rule the Google path enforces: an unverified password account
        # must not be claimable by signing in with a matching social email.
        if not user.is_verified:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "An account with this email already exists but is not verified. "
                    "Sign in with your password and verify your email first."
                ),
            )
    else:
        # The name arrives only now, on this one request, or not at all.
        full_name = clean_person_name(payload.full_name or "") or email.split("@")[0]
        user = User(
            full_name=full_name,
            email=email,
            hashed_password=None,
            is_verified=email_verified,
        )
        db.add(user)
        db.flush()

    db.add(
        UserAuthAccount(
            user_id=user.id,
            provider=AuthProvider.APPLE,
            provider_user_id=apple_sub,
            provider_email=email,
        )
    )
    db.commit()
    db.refresh(user)

    if is_new_user:
        record_user_event(
            db,
            user_id=str(user.id),
            event_type=USER_SIGNUP,
            action="user.signup",
            entity_type="user",
            entity_id=str(user.id),
            metadata={"email": user.email, "provider": "apple"},
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )

    return build_auth_token(
        db,
        user,
        request=request,
        login_event_type=USER_APPLE_AUTH,
        login_method="apple",
    )


def build_auth_token(
    db: Session,
    user: User,
    *,
    request: Request | None = None,
    login_event_type: str = USER_LOGIN,
    login_method: str = "password",
) -> AuthToken:
    user.last_login_at = datetime.now(UTC)
    db.commit()
    db.refresh(user)

    record_user_event(
        db,
        user_id=str(user.id),
        event_type=login_event_type,
        action="user.login",
        entity_type="user",
        entity_id=str(user.id),
        metadata={
            "email": user.email,
            "role": user.role.value,
            "method": login_method,
        },
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )

    access_token = create_access_token(
        subject=str(user.id),
        token_version=int(getattr(user, "token_version", 0) or 0),
    )
    return AuthToken(
        access_token=access_token,
        expires_in=settings.access_token_expire_minutes * 60,
        user=user,
    )


def verify_user_email(
    db: Session,
    user: User,
    payload: VerifyEmailRequest,
) -> User:
    if user.is_verified:
        return user

    if not user.email_verification_code_hash or not user.email_verification_expires_at:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No verification code is active. Request a new code and try again.",
        )

    if user.email_verification_expires_at < datetime.now(UTC):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This verification code has expired. Request a new one and try again.",
        )

    expected_hash = _hash_email_verification_code(user.email, payload.code)
    if not secrets.compare_digest(expected_hash, user.email_verification_code_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That verification code is not correct.",
        )

    user.is_verified = True
    _clear_email_verification_code(user)
    create_notification_event(
        db,
        user,
        kind="email_verified",
        title="Your email is verified",
        body="You can now use everything on ODOS.",
        icon="mail-outline",
        accent="success",
        action_label="View profile",
        route_type="profile",
        route_target_id=str(user.id),
    )
    db.commit()
    db.refresh(user)
    _dispatch_email_verified_success(user)
    return user


def confirm_email_verification(
    db: Session,
    payload: "ConfirmEmailVerificationRequest",
    request: Request | None = None,
) -> AuthToken:
    """Verify an email without a session, and sign the account in.

    Needed because enforcement created a deadlock: an unverified account
    cannot log in, and the authenticated verify endpoint needs a login. The
    six-digit code is the secret here, exactly as it is in the password-reset
    code step, and it is single-use, time-limited and rate-limited by IP and
    address.

    Returning a session is the point. The alternative is verifying and then
    asking for the password again on the next screen, which is a worse
    experience for no security gain -- they have just proven control of both
    the password (at signup) and the inbox.

    That is also exactly why this must never return a session without
    checking a live code: it is an unauthenticated endpoint that mints
    logins, and the code is the whole of the proof.
    """
    normalized_email = payload.email.lower()
    user = db.scalar(select(User).where(User.email == normalized_email))

    # Deliberately the same refusal whether the address is unknown or the code
    # is wrong: this endpoint takes no password, so distinguishing them would
    # turn it into a way to discover who has an ODOS account.
    generic = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="That code is incorrect or has expired. Request a new one.",
    )
    if not user or not user.is_active:
        raise generic

    # NOT short-circuited on `is_verified`. Returning a session for an
    # already-verified account without checking the code would hand anyone who
    # knows a registered address a valid login for it -- this endpoint takes
    # no password, so the code is the only thing being proven. An account that
    # is already verified has no live code, so it falls through to the generic
    # refusal below and signs in with its password like anyone else.
    if not user.email_verification_code_hash or not user.email_verification_expires_at:
        raise generic
    if user.email_verification_expires_at < datetime.now(UTC):
        raise generic
    if user.email_verification_code_hash != _hash_email_verification_code(normalized_email, payload.code):
        raise generic

    user.is_verified = True
    _clear_email_verification_code(user)
    db.commit()
    db.refresh(user)

    try:
        send_email_verified_success(to_email=user.email, to_name=user.full_name)
    except Exception:  # noqa: BLE001 - a confirmation email must not undo the verification
        logger.warning("Could not send the email-verified confirmation to %s", user.id)

    return build_auth_token(
        db, user, request=request, login_event_type=USER_LOGIN, login_method="email_verification"
    )


def resend_email_verification_public(
    db: Session,
    payload: "ResendEmailVerificationRequest",
    background: BackgroundTasks,
) -> MessageResponse:
    """Resend without a session, answering the same way regardless.

    Neutral response for the same reason `forgot-password` is neutral: an
    endpoint that takes only an address must not report whether that address
    is registered.
    """
    neutral = MessageResponse(
        message="If that address needs verifying, a new code is on its way."
    )
    normalized_email = payload.email.lower()
    user = db.scalar(select(User).where(User.email == normalized_email))
    if not user or not user.is_active or user.is_verified:
        return neutral

    try:
        _enforce_resend_cooldown(user.email_verification_sent_at)
    except HTTPException:
        # The cooldown is real, but saying "wait 48 seconds" here would
        # confirm the address exists. The limiter above already caps abuse.
        return neutral

    code = _set_email_verification_code(user)
    db.commit()
    _mail_code_after_the_answer(background, send_email_verification_code, user=user, code=code)
    return neutral


def resend_verification_code(db: Session, user: User) -> MessageResponse:
    if user.is_verified:
        return MessageResponse(message="This email address is already verified.")

    _enforce_resend_cooldown(user.email_verification_sent_at)

    code = _set_email_verification_code(user)
    db.commit()
    db.refresh(user)
    _dispatch_email_verification_code(user=user, code=code, strict=True)
    return MessageResponse(
        message="We sent a new verification code to your email address."
    )


def request_password_reset(
    db: Session,
    payload: ForgotPasswordRequest,
    background: BackgroundTasks,
) -> MessageResponse:
    normalized_email = payload.email.lower()
    user = db.scalar(select(User).where(User.email == normalized_email))

    # Allow Google-only accounts (no password yet) to set one via email OTP.
    if not user or not user.is_active:
        return MessageResponse(
            message="If that email is registered, a reset code is on the way."
        )

    # Same generic response either way — a 429 here would let a caller distinguish
    # "this email exists and is on cooldown" from "this email doesn't exist," which
    # defeats the point of the identical response above. Just don't re-send.
    if user.password_reset_sent_at:
        sent_at = user.password_reset_sent_at
        sent_at_utc = sent_at if sent_at.tzinfo else sent_at.replace(tzinfo=UTC)
        if (datetime.now(UTC) - sent_at_utc).total_seconds() < OTP_RESEND_COOLDOWN_SECONDS:
            return MessageResponse(
                message="If that email is registered, a reset code is on the way."
            )

    code = _set_password_reset_code(user)
    db.commit()
    _mail_code_after_the_answer(background, send_password_reset_code, user=user, code=code)
    return MessageResponse(
        message="If that email is registered, a reset code is on the way."
    )


def verify_password_reset_code(
    db: Session,
    payload: VerifyPasswordResetCodeRequest,
) -> PasswordResetTokenResponse:
    normalized_email = payload.email.lower()
    user = db.scalar(select(User).where(User.email == normalized_email))

    # One answer for all of them. Saying which would tell a stranger that the
    # address has an account.
    if (
        not user
        or not user.is_active
        or not user.password_reset_code_hash
        or not user.password_reset_expires_at
        or user.password_reset_expires_at < datetime.now(UTC)
        or not secrets.compare_digest(
            _hash_email_verification_code(user.email, payload.code), user.password_reset_code_hash
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That code is incorrect or has expired. Request a new one.",
        )

    # One-time OTP: clear before minting the reset JWT.
    _clear_password_reset_code(user)
    db.commit()

    reset_token = create_password_reset_token(
        subject=str(user.id),
        email=user.email,
        token_version=int(getattr(user, "token_version", 0) or 0),
    )
    return PasswordResetTokenResponse(
        message="Reset code verified successfully.",
        reset_token=reset_token,
    )


def reset_password(
    db: Session,
    payload: ResetPasswordRequest,
) -> MessageResponse:
    normalized_email = payload.email.lower()
    try:
        token_payload = decode_access_token(payload.reset_token)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This password reset session is no longer valid. Start again.",
        ) from exc

    if token_payload.get("purpose") != "password_reset":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This password reset session is not valid.",
        )

    user = db.scalar(select(User).where(User.email == normalized_email))
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="We couldn't reset the password for that account.",
        )

    if token_payload.get("sub") != str(user.id) or token_payload.get("email") != normalized_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This password reset session does not match the account.",
        )

    # Single use. Completing a reset bumps `token_version` below, so a token
    # issued against the previous value stops matching and cannot be replayed.
    # Without this a token stayed valid for its full fifteen minutes no matter
    # how many times it was submitted -- anyone who obtained one could keep
    # changing the password, including after the owner had changed it back.
    #
    # A token minted before this shipped carries no `tv` and is refused rather
    # than trusted: reset tokens live fifteen minutes, so at worst someone
    # mid-reset during a deploy asks for a new code.
    issued_version = token_payload.get("tv")
    if not isinstance(issued_version, int) or issued_version != int(getattr(user, "token_version", 0) or 0):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This password reset session has already been used. Request a new code.",
        )

    # A reset that sets the same password back is not a reset. Someone who came
    # here because they think their password is compromised would leave believing
    # they had changed it, and the old one would still work -- which is the one
    # outcome this flow must not produce.
    #
    # Checked after the token, so an invalid session is still reported as an
    # invalid session rather than leaking whether a guessed password was right.
    #
    # A Google-only account has no password yet, so there is nothing to compare.
    if user.hashed_password and verify_password(payload.new_password, user.hashed_password):
        # 422, not 400. Every 400 from this endpoint means the reset session is
        # dead, and clients act on that by throwing the person back to the code
        # step -- which for this error would be a lie, and would cost them a
        # working token. The session is fine; the password is the problem.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="That is your current password. Choose a different one.",
        )

    user.hashed_password = hash_password(payload.new_password)
    user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
    _clear_password_reset_code(user)
    if not user.is_verified:
        # The reset code went to this address, which is what confirming it proves.
        user.is_verified = True
        _clear_email_verification_code(user)
    create_notification_event(
        db,
        user,
        kind="password_changed",
        title="Your password was changed",
        body="If this wasn't you, reset it now and message ODOS support.",
        icon="person-outline",
        accent="neutral",
        action_label="Open profile",
        route_type="profile",
        route_target_id=str(user.id),
    )
    user.expo_push_token = user.push_session_key = None
    db.commit()
    db.refresh(user)
    # Someone else's wrong guesses must not keep out the owner who just proved the address.
    _clear_login_attempts(normalized_email)
    realtime_manager.close_user_sync(str(user.id))
    _dispatch_password_changed_success(user)

    return MessageResponse(message="Your password has been updated successfully.")


def send_phone_verification_code_for_user(
    db: Session,
    user: User,
    payload: SendPhoneVerificationRequest,
) -> MessageResponse:
    phone_number = normalize_ghana_phone(payload.phone_number)

    if payload.link_to_profile and user.phone_verified and user.phone_number == phone_number:
        return MessageResponse(message="This phone number is already verified.")

    if (
        not payload.link_to_profile
        and is_phone_verified_for_user(db, user, phone_number)
    ):
        return MessageResponse(message="This phone number is already verified.")

    if payload.link_to_profile:
        existing_phone = _phone_holder(db, phone_number, besides=user)
        if existing_phone and existing_phone.phone_verified:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This phone number is already linked to another account.",
            )

    _enforce_resend_cooldown(user.phone_verification_sent_at)

    if settings.arkesel_is_configured:
        _set_phone_verification_pending(user, phone_number)
        code = ""
    else:
        code = _set_phone_verification_code(user, phone_number)

    db.commit()
    db.refresh(user)

    try:
        send_phone_verification_code(phone_number=phone_number, code=code)
    except ArkeselSmsError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.exception("Failed to dispatch phone verification SMS")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We couldn't send a verification code right now. Try again shortly.",
        ) from exc

    return MessageResponse(
        message=f"We sent a 6-digit code to {phone_number}."
    )


def verify_user_phone(
    db: Session,
    user: User,
    payload: VerifyPhoneRequest,
) -> User:
    phone_number = normalize_ghana_phone(payload.phone_number)

    if (
        not user.phone_verification_expires_at
        or user.phone_verification_phone != phone_number
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Request a new verification code for this number.",
        )

    if user.phone_verification_expires_at < datetime.now(UTC):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This verification code has expired. Request a new one.",
        )

    if settings.arkesel_is_configured:
        try:
            verify_arkesel_otp(phone_number=phone_number, code=payload.code)
        except ArkeselSmsError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
    else:
        if not user.phone_verification_code_hash:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Request a new verification code for this number.",
            )
        expected_hash = _hash_phone_verification_code(phone_number, payload.code)
        if not secrets.compare_digest(
            expected_hash, user.phone_verification_code_hash
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That verification code is not correct.",
            )

    if payload.link_to_profile:
        existing_phone = _phone_holder(db, phone_number, besides=user)
        if existing_phone and existing_phone.phone_verified:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This phone number is already linked to another account.",
            )

        if existing_phone:
            existing_phone.phone_number = None
            db.flush()
        user.phone_number = phone_number
        user.phone_verified = True

    record_verified_phone(db, user, phone_number)
    _clear_phone_verification_code(user)

    try:
        db.commit()
        db.refresh(user)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This phone number is already linked to another account.",
        ) from None

    return user


def get_user_verified_phones(db: Session, user: User) -> list[str]:
    return list_verified_phones(db, user)


def update_user_profile(db: Session, user: User, payload: UserUpdate) -> User:
    may_be_empty = {"phone_number", "avatar_url", "date_of_birth", "gender", "city", "region"}
    updates = {
        field: value
        for field, value in payload.model_dump(exclude_unset=True).items()
        if value is not None or field in may_be_empty
    }

    if "phone_number" in updates:
        requested_phone = updates.pop("phone_number")
        if requested_phone is None or requested_phone == "":
            user.phone_number = None
            user.phone_verified = False
            _clear_phone_verification_code(user)
        elif (
            requested_phone != user.phone_number
            or not user.phone_verified
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Verify your phone number before saving it to your profile.",
            )

    # A photo is uploaded, never named: an address set here could point anywhere,
    # and be fetched by everyone who sees this person's name. Null takes it off.
    replaced_photo = None
    picked_on_phone = str(updates.get("avatar_url") or "https:")
    if not picked_on_phone.startswith(("http:", "https:")):
        # Shopping app builds already in the stores send the photo's place on the phone
        # along with the profile. Nobody else can open it, and the rest must still save.
        updates.pop("avatar_url")
    if "avatar_url" in updates and updates["avatar_url"] != user.avatar_url:
        if updates["avatar_url"] is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Upload the photo itself to change your profile picture.",
            )
        replaced_photo = user.avatar_url

    for field, value in updates.items():
        setattr(user, field, value)

    # `vendor_notify_orders` is the source of truth going forward, but the
    # legacy `vendor_order_notifications` column is still read directly by
    # SQL queries (e.g. the vendor order reminder sweep) and older mobile
    # builds, so keep both in sync no matter which one the client sent.
    if "vendor_notify_orders" in updates:
        user.vendor_order_notifications = user.vendor_notify_orders
    elif "vendor_order_notifications" in updates:
        user.vendor_notify_orders = user.vendor_order_notifications

    try:
        db.commit()
        db.refresh(user)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="We couldn't save those profile changes.",
        ) from None

    remove_profile_photo(db, replaced_photo)
    return user


async def set_profile_photo(db: Session, user: User, photo: UploadFile) -> User:
    previous = user.avatar_url
    user.avatar_url = await save_image_upload(photo, folder=PROFILE_PHOTO_FOLDER)
    db.commit()
    db.refresh(user)
    await run_in_threadpool(remove_profile_photo, db, previous)
    return user
