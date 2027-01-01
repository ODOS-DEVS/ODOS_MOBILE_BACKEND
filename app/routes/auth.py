from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Request, UploadFile, status
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.controllers.auth_controller import (
    apple_auth_user,
    confirm_email_verification,
    get_user_verified_phones,
    google_auth_user,
    login_user,
    request_password_reset,
    resend_email_verification_public,
    resend_verification_code,
    reset_password,
    send_phone_verification_code_for_user,
    set_profile_photo,
    signup_user,
    update_user_profile,
    verify_password_reset_code,
    verify_user_email,
    verify_user_phone,
)
from app.core.auth import get_current_user, oauth2_scheme_optional
from app.core.database import get_db
from app.core.phone import normalize_ghana_mobile
from app.core.rate_limit import (
    limit_apple_auth,
    limit_forgot_password,
    limit_google_auth,
    limit_login,
    limit_profile_photo,
    limit_resend_email_verification,
    limit_resend_email_verification_by_email,
    limit_reset_password,
    limit_send_phone_code,
    limit_signup,
    limit_verify_email,
    limit_verify_email_by_email,
    limit_verify_phone,
    limit_verify_reset_code,
)
from app.models import User
from app.schemas.user import (
    AppleAuthRequest,
    AuthToken,
    ConfirmEmailVerificationRequest,
    ForgotPasswordRequest,
    GoogleAuthRequest,
    LogoutRequest,
    LogoutResponse,
    MessageResponse,
    PasswordResetTokenResponse,
    ResendEmailVerificationRequest,
    ResetPasswordRequest,
    SendPhoneVerificationRequest,
    UserCreate,
    UserLogin,
    UserRead,
    UserUpdate,
    VerifiedPhonesResponse,
    VerifyEmailRequest,
    VerifyPasswordResetCodeRequest,
    VerifyPhoneRequest,
)
from app.services.session_service import end_all_sessions, end_session

router = APIRouter(tags=["auth"])


@router.post(
    "/signup",
    response_model=UserRead,
    status_code=status.HTTP_201_CREATED,
)
def signup(
    user_data: UserCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    limit_signup(request)
    return signup_user(db, user_data, request=request)


@router.post("/login", response_model=AuthToken)
async def login(
    request: Request,
    db: Session = Depends(get_db),
):
    content_type = request.headers.get("content-type", "").lower()

    try:
        if (
            "application/x-www-form-urlencoded" in content_type
            or "multipart/form-data" in content_type
        ):
            form_data = await request.form()
            credentials = UserLogin(
                email=str(form_data.get("username", "")),
                password=str(form_data.get("password", "")),
            )
        else:
            payload = await request.json()
            credentials = UserLogin.model_validate(payload)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from exc
    except (ValueError, RecursionError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Send your email and password.",
        ) from exc

    # The body had to be awaited, which makes this an async route; the rest is
    # blocking (Redis rate limit, the password hash, the database), so it runs
    # in the threadpool rather than stalling every other request (INT-009).
    await run_in_threadpool(limit_login, request, credentials.email)
    return await run_in_threadpool(login_user, db, credentials, request=request)


@router.post("/google", response_model=AuthToken)
def google_auth(
    payload: GoogleAuthRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    limit_google_auth(request)
    return google_auth_user(db, payload, request=request)


@router.post("/apple", response_model=AuthToken)
def apple_auth(
    payload: AppleAuthRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    limit_apple_auth(request)
    return apple_auth_user(db, payload, request=request)


@router.post("/verify-email", response_model=UserRead)
def verify_email(
    payload: VerifyEmailRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    limit_verify_email(current_user)
    return verify_user_email(db, current_user, payload)


@router.post("/forgot-password", response_model=MessageResponse)
def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
):
    limit_forgot_password(request, payload.email)
    return request_password_reset(db, payload, background)


@router.post("/verify-reset-code", response_model=PasswordResetTokenResponse)
def verify_reset_code(
    payload: VerifyPasswordResetCodeRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    limit_verify_reset_code(request, payload.email)
    return verify_password_reset_code(db, payload)


@router.post("/reset-password", response_model=MessageResponse)
def reset_password_route(
    payload: ResetPasswordRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    limit_reset_password(request)
    return reset_password(db, payload)


@router.post("/verify-email/confirm", response_model=AuthToken)
def confirm_email_verification_route(
    payload: ConfirmEmailVerificationRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """Verify an email and sign in, for an account that cannot log in yet.

    The authenticated `/verify-email` above stays exactly as it is -- the
    mobile app verifies from inside a session and must keep working.
    """
    limit_verify_email_by_email(request, payload.email)
    return confirm_email_verification(db, payload, request=request)


@router.post("/verify-email/resend", response_model=MessageResponse)
def resend_email_verification_public_route(
    payload: ResendEmailVerificationRequest,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
):
    limit_resend_email_verification_by_email(request, payload.email)
    return resend_email_verification_public(db, payload, background)


@router.post("/resend-verification-code", response_model=MessageResponse)
def resend_email_verification_code(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    limit_resend_email_verification(current_user)
    return resend_verification_code(db, current_user)


@router.post("/phone/send-code", response_model=MessageResponse)
def send_phone_verification_code_route(
    payload: SendPhoneVerificationRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    # Read as a number first: the same phone written another way has one limit.
    payload.phone_number = normalize_ghana_mobile(payload.phone_number)
    limit_send_phone_code(current_user, payload.phone_number)
    return send_phone_verification_code_for_user(db, current_user, payload)


@router.post("/phone/verify", response_model=UserRead)
def verify_phone_route(
    payload: VerifyPhoneRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    limit_verify_phone(current_user)
    return verify_user_phone(db, current_user, payload)


@router.get("/phone/verified", response_model=VerifiedPhonesResponse)
def list_verified_phones_route(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return VerifiedPhonesResponse(phones=get_user_verified_phones(db, current_user))


@router.get("/me", response_model=UserRead)
def me(current_user: Annotated[User, Depends(get_current_user)]):
    return current_user


@router.patch("/me", response_model=UserRead)
def update_me(
    payload: UserUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_user_profile(db, current_user, payload)


@router.put("/me/photo", response_model=UserRead)
async def put_my_photo(
    current_user: Annotated[User, Depends(get_current_user)],
    photo: Annotated[UploadFile, File()],
    db: Session = Depends(get_db),
):
    """Replace the profile photo. `PATCH /me` with a null `avatar_url` takes it off."""
    limit_profile_photo(current_user)
    return await set_profile_photo(db, current_user, photo)


@router.post("/logout", response_model=LogoutResponse)
def logout(
    token: Annotated[str | None, Depends(oauth2_scheme_optional)],
    payload: LogoutRequest | None = None,
    db: Session = Depends(get_db),
):
    """End this sign-in. Safe to repeat, and never refuses: a client that is
    already signed out has nothing to be told off about."""
    end_session(db, token, rider_offline=payload is not None and payload.rider_offline)
    return LogoutResponse(message="You're signed out.")


@router.post("/logout-all", response_model=LogoutResponse)
def logout_all(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """End every sign-in on this account, for a lost phone."""
    end_all_sessions(db, current_user)
    return LogoutResponse(message="You're signed out on all your devices.")
