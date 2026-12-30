import logging

import httpx

from app.core.config import settings
from app.core.phone import to_international_ghana_phone

logger = logging.getLogger(__name__)

ARKESEL_OTP_GENERATE_URL = "https://sms.arkesel.com/api/otp/generate"
ARKESEL_OTP_VERIFY_URL = "https://sms.arkesel.com/api/otp/verify"
ARKESEL_SMS_SEND_URL = "https://sms.arkesel.com/api/v2/sms/send"


class ArkeselSmsError(Exception):
    def __init__(self, message: str, *, status_code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def _arkesel_headers() -> dict[str, str]:
    return {
        "api-key": settings.arkesel_api_key.strip(),
        "Content-Type": "application/json",
    }


def send_sms(*, phone_number: str, message: str) -> None:
    from app.services.email_outbox import outbox_is_active, store_text

    if outbox_is_active():
        store_text(phone_number=phone_number, message=message)
        return
    if not settings.arkesel_is_configured:
        # Without a key it would be refused anyway, after sending the number and the text out.
        raise ArkeselSmsError("Text messages aren't set up here.")
    international_number = to_international_ghana_phone(phone_number)
    payload = {
        "sender": settings.arkesel_sender_id.strip(),
        "message": message.strip()[:480],
        "recipients": [international_number],
    }

    try:
        response = httpx.post(
            ARKESEL_SMS_SEND_URL,
            headers=_arkesel_headers(),
            json=payload,
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        logger.exception("Arkesel SMS send request failed")
        raise ArkeselSmsError(
            "We couldn't send that text message right now. Try again shortly."
        ) from exc

    data = response.json() if response.content else {}
    status = str(data.get("status", "")).lower()
    code = str(data.get("code", ""))
    is_success = response.status_code < 400 and (
        status == "success" or code in {"1000", "1100", "ok"}
    )
    if not is_success:
        api_message = data.get("message") or "Failed to send text message."
        logger.error(
            "Arkesel SMS send failed for %s: http=%s status=%s code=%s message=%s body=%s",
            international_number,
            response.status_code,
            status,
            code,
            api_message,
            data,
        )
        raise ArkeselSmsError(api_message, status_code=code or None)


def generate_otp(*, phone_number: str) -> None:
    international_number = to_international_ghana_phone(phone_number)
    payload = {
        "expiry": settings.phone_verification_code_expire_minutes,
        "length": 6,
        "medium": "sms",
        "type": "numeric",
        "message": settings.arkesel_otp_message,
        "number": international_number,
        "sender_id": settings.arkesel_sender_id.strip(),
    }

    try:
        response = httpx.post(
            ARKESEL_OTP_GENERATE_URL,
            headers=_arkesel_headers(),
            json=payload,
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        logger.exception("Arkesel OTP generate request failed")
        raise ArkeselSmsError(
            "We couldn't send a verification code right now. Try again shortly."
        ) from exc

    data = response.json() if response.content else {}
    status = str(data.get("status", "")).lower()
    code = str(data.get("code", ""))
    is_success = (
        response.status_code < 400
        and status != "error"
        and (code in {"1000", "1100"} or status == "success")
    )
    if not is_success:
        message = data.get("message") or "Failed to send verification code."
        logger.error(
            "Arkesel OTP generate failed for %s: http=%s status=%s code=%s message=%s body=%s",
            international_number,
            response.status_code,
            status,
            code,
            message,
            data,
        )
        if code in {"1007", "1008", "105", "402"} or "insufficient balance" in str(message).lower():
            raise ArkeselSmsError(
                "We couldn't send a verification code right now. Please try again shortly.",
                status_code=code or None,
            )
        raise ArkeselSmsError(message, status_code=code or None)


def verify_otp(*, phone_number: str, code: str) -> None:
    international_number = to_international_ghana_phone(phone_number)
    payload = {
        "code": code.strip(),
        "number": international_number,
    }

    try:
        response = httpx.post(
            ARKESEL_OTP_VERIFY_URL,
            headers=_arkesel_headers(),
            json=payload,
            timeout=20.0,
        )
    except httpx.HTTPError as exc:
        logger.exception("Arkesel OTP verify request failed")
        raise ArkeselSmsError(
            "We couldn't verify that code right now. Try again shortly."
        ) from exc

    data = response.json() if response.content else {}
    status = str(data.get("status", "")).lower()
    status_code = str(data.get("code", ""))
    is_success = (
        response.status_code < 400
        and status != "error"
        and (status_code == "1100" or status == "success")
    )
    if not is_success:
        message = data.get("message") or "That verification code is not correct."
        logger.warning(
            "Arkesel OTP verify rejected for %s: status=%s code=%s message=%s",
            international_number,
            response.status_code,
            status_code,
            message,
        )
        raise ArkeselSmsError(message, status_code=status_code or None)
