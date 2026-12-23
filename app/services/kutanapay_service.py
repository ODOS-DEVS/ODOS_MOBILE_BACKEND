"""KutanaPay hosted checkout.

Replaces iPay as the collections gateway. Three differences from iPay shape the
code below, and all three are improvements:

**There is a JSON initiate.** ``POST /api/v1/merchants/checkouts`` answers with
a ``checkout_url``, so the app can be handed a plain URL. iPay had no such
endpoint -- it took an HTML form POST and answered with a page, which is why the
old integration had to render a self-submitting form.

**The webhook is signed.** ``X-Webhook-Signature: sha256=<hex>`` is an
HMAC-SHA256 of the raw request body. iPay's IPN carried no signature at all, so
it could only ever be a hint to go and ask. Here the callback can be trusted --
though the amount is still re-checked against the order before anything is
released, because a signature proves origin, not correctness.

**Amounts are in major units.** KutanaPay quotes ``150.00`` GHS where Paystack
counts pesewas and iPay counted subunits. ``Order.total_amount`` is already GHS,
so it is sent unchanged; what comes back is converted to subunits for the ledger
comparison. Getting this backwards charges a customer 100x or 1/100x, so the two
directions are kept in named helpers rather than inline arithmetic.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import uuid
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import requests
from fastapi import HTTPException, status

from app.core.config import settings

# Sent as meta_data.order_reference so a checkout can be traced back from the
# KutanaPay dashboard without opening our database.
_REFERENCE_PREFIX = "odos"

PAID_STATUSES = frozenset({"paid", "completed", "approved"})
PENDING_STATUSES = frozenset({"pending", "processing", "created"})
FAILED_STATUSES = frozenset({"failed", "rejected", "cancelled", "expired", "timeout"})

# The documented signature header, and the prefix its value carries.
SIGNATURE_HEADER = "X-Webhook-Signature"
_SIGNATURE_PREFIX = "sha256="

_TIMEOUT_SECONDS = 30

logger = logging.getLogger(__name__)

# How much of a gateway error body to log. Enough to carry a real message,
# bounded so a stray HTML page cannot flood the log.
_ERROR_BODY_LIMIT = 500


def generate_reference() -> str:
    """Our own reference for the checkout.

    KutanaPay issues its own ``payment_reference`` (``PAY-K7M2Q9X4``), but the
    order has to be findable before that value exists -- the row is written
    before the gateway is called. This is what the PaymentTransaction is keyed
    on; the gateway's reference is stored alongside once it answers.
    """
    return f"{_REFERENCE_PREFIX}-{uuid.uuid4().hex}"


# Ghana's country code, and the length of a subscriber number without the
# national trunk "0" (024 123 4567 -> 241234567).
_GHANA_COUNTRY_CODE = "233"
_GHANA_SUBSCRIBER_DIGITS = 9


def normalize_msisdn(raw_phone: str | None) -> str | None:
    """Put a phone number in the international form KutanaPay's page expects.

    Their checkout renders a literal "+" and appends whatever it is handed, so
    a local "0557337520" is displayed as "+0557337520" -- a number in no
    country's plan. The network selector cannot parse that either, so it falls
    back to its first option (Airtel) regardless of the customer's actual
    network, and the approval prompt is sent to a network the number does not
    belong to. It never arrives and the checkout expires with no error.

    So the trunk "0" is swapped for the country code and the "+" is left off,
    because the page supplies it. Digits only: the page concatenates, and a
    space or dash survives into the field.

    Numbers already carrying a country code are passed through, and anything
    that is not recognisably Ghanaian is returned cleaned but otherwise
    untouched rather than forced into +233 -- guessing a country code is how
    you charge a stranger.
    """
    if not raw_phone:
        return None

    digits = "".join(character for character in raw_phone if character.isdigit())
    if not digits:
        return None

    # "00" is the international dialling prefix -- 00233... is the same number
    # as +233..., and leaving it on makes the country code unrecognisable.
    if digits.startswith("00"):
        digits = digits[2:]
        if not digits:
            return None

    # Already international: 233 + 9 digits.
    if digits.startswith(_GHANA_COUNTRY_CODE) and len(digits) == len(
        _GHANA_COUNTRY_CODE
    ) + _GHANA_SUBSCRIBER_DIGITS:
        return digits

    # Local trunk form: 0 + 9 digits.
    if digits.startswith("0") and len(digits) == _GHANA_SUBSCRIBER_DIGITS + 1:
        return f"{_GHANA_COUNTRY_CODE}{digits[1:]}"

    # Bare subscriber number, no trunk prefix and no country code.
    if len(digits) == _GHANA_SUBSCRIBER_DIGITS:
        return f"{_GHANA_COUNTRY_CODE}{digits}"

    return digits


def ensure_kutanapay_configured() -> None:
    """Refuse early when this box has no payment credentials.

    "Temporarily unavailable" was the only thing this ever said, which reads
    as an outage someone should wait out. On an environment that simply has no
    `KUTANAPAY_API_KEY` -- staging, every developer's laptop -- waiting does
    not help, and a tester pressing Pay has no way to tell the two apart.

    Production says the ambiguous thing on purpose: a shopper does not need to
    know which of our keys is missing, only that they should try again. Every
    other environment says what is actually wrong.
    """

    if settings.kutanapay_is_configured:
        return

    if settings.environment_is_production:
        detail = "Card and mobile money payments are temporarily unavailable."
    else:
        detail = (
            "Payments are not configured on this environment. "
            "Set KUTANAPAY_API_KEY to enable them."
        )

    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail
    )


def _headers() -> dict[str, str]:
    return {
        "x-api-key": settings.kutanapay_api_key.strip(),
        "Content-Type": "application/json",
    }


def _url(path: str) -> str:
    return f"{settings.kutanapay_base_url.rstrip('/')}{path}"


def _unwrap(payload: Any, *, context: str) -> dict[str, Any]:
    """Pull ``data`` out of KutanaPay's ``{data, message, status}`` envelope.

    Raises rather than returning a half-answer: a checkout we cannot read is a
    checkout we must not treat as paid.
    """
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"The payment provider returned an unreadable response ({context}).",
        )
    data = payload.get("data")
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"The payment provider returned no checkout details ({context}).",
        )
    return data


def promote_fragment_token(checkout_url: str) -> str:
    """Move KutanaPay's ``#token=`` into the query string.

    Their checkout page prefers the fragment, and the moment it reads one it
    calls ``history.replaceState`` to strip it back off the URL. Nothing can
    recover it after that, so any reload -- and an in-app browser reloads
    readily -- lands on a page with no token and renders "This payment link is
    missing its token".

    The same page falls back to ``?token=`` read from the query string, which
    survives both that replaceState and a reload. So it is handed the token
    there instead. A fragment is dropped only once its token is safely in the
    query; anything we do not recognise is passed through untouched.
    """
    parts = urlsplit(checkout_url)
    if not parts.fragment:
        return checkout_url

    fragment_token = dict(parse_qsl(parts.fragment)).get("token")
    if not fragment_token:
        return checkout_url

    query = dict(parse_qsl(parts.query))
    query.setdefault("token", fragment_token)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def create_checkout(
    *,
    amount: float,
    reference: str,
    customer_email: str,
    customer_name: str | None = None,
    customer_phone: str | None = None,
    description: str | None = None,
    order_id: str | None = None,
    redirect_url: str | None = None,
) -> dict[str, Any]:
    """Create a hosted checkout and return KutanaPay's ``data`` object.

    ``amount`` is in cedis, not pesewas -- see the module docstring.
    """
    ensure_kutanapay_configured()

    body: dict[str, Any] = {
        "customer_email": customer_email,
        "amount": round(float(amount), 2),
        "currency_code": settings.kutanapay_currency,
        "meta_data": {
            "order_reference": reference,
            "source": "odos-mobile",
        },
    }
    if customer_name:
        body["customer_name"] = customer_name
    normalized_phone = normalize_msisdn(customer_phone)
    if normalized_phone:
        body["customer_phone"] = normalized_phone
    if description:
        body["description"] = description
    if order_id:
        body["meta_data"]["order_id"] = order_id
    # Where KutanaPay sends the customer once they have paid. Overrides the
    # "Success redirect URL" saved in the merchant dashboard, which is the
    # whole reason to send it: the dashboard holds one address for every
    # payment the account takes, while this one carries THIS payment's
    # reference, so the page they land on knows what to confirm instead of
    # having to guess from browser storage.
    #
    # The API requires an https address or an app link (odosmobileexpo://…)
    # and rejects anything else with a 400, so callers hand over one of those
    # or nothing at all.
    if redirect_url:
        body["redirect_url"] = redirect_url

    try:
        response = requests.post(
            _url("/api/v1/merchants/checkouts"),
            json=body,
            headers=_headers(),
            timeout=_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="We couldn't reach the payment provider. Please try again.",
        ) from exc

    if response.status_code >= 400:
        # The customer gets a generic message; the operator needs the real one.
        # Without this a rejected checkout is untraceable -- it could be an
        # unauthorised key, a bad amount, a disabled currency or a wrong host,
        # and all four look identical from the outside.
        logger.error(
            "KutanaPay rejected a checkout (reference=%s): HTTP %s %s",
            reference,
            response.status_code,
            response.text[:_ERROR_BODY_LIMIT],
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment provider rejected this checkout. Please try again.",
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment provider returned an unreadable response.",
        ) from exc

    data = _unwrap(payload, context="create")
    checkout_url = data.get("checkout_url")
    if not checkout_url:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment provider did not return a checkout link.",
        )
    data["checkout_url"] = promote_fragment_token(checkout_url)
    return data


def get_checkout(checkout_id: str) -> dict[str, Any]:
    """Read one checkout. Used to reconcile when a webhook is missed."""
    ensure_kutanapay_configured()

    try:
        response = requests.get(
            _url(f"/api/v1/merchants/checkouts/{checkout_id}"),
            headers=_headers(),
            timeout=_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="We couldn't reach the payment provider. Please try again.",
        ) from exc

    if response.status_code == 404:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="We couldn't find that payment with the provider.",
        )
    if response.status_code >= 400:
        logger.error(
            "KutanaPay could not confirm a checkout (id=%s): HTTP %s %s",
            checkout_id,
            response.status_code,
            response.text[:_ERROR_BODY_LIMIT],
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment provider could not confirm this payment.",
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The payment provider returned an unreadable response.",
        ) from exc

    return _unwrap(payload, context="status")


def cancel_checkout(checkout_id: str) -> bool:
    """Cancel a still-pending checkout. Returns False rather than raising.

    Cancellation is housekeeping -- a paid or already-closed checkout simply
    cannot be cancelled, and that is not an error worth failing a request over.
    """
    if not settings.kutanapay_is_configured:
        return False
    try:
        response = requests.post(
            _url(f"/api/v1/merchants/checkouts/{checkout_id}/cancel"),
            headers=_headers(),
            timeout=_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        return False
    return response.status_code < 400


def verify_webhook_signature(raw_body: bytes, signature_header: str | None) -> bool:
    """Check ``X-Webhook-Signature`` against the raw body.

    The body must be the bytes as received. Re-serialising parsed JSON changes
    key order and whitespace, and the HMAC then never matches.
    """
    secret = (settings.kutanapay_webhook_secret or "").strip()
    if not secret or not signature_header:
        return False
    if not signature_header.startswith(_SIGNATURE_PREFIX):
        return False

    expected = signature_header[len(_SIGNATURE_PREFIX):]
    computed = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(computed, expected)


def normalize_status(raw_status: Any) -> str:
    """Collapse KutanaPay's statuses onto paid / pending / failed.

    Anything unrecognised is treated as pending rather than failed: a status we
    do not know about is a reason to ask again, not a reason to tell a customer
    their payment did not work.
    """
    value = str(raw_status or "").strip().lower()
    if value in PAID_STATUSES:
        return "paid"
    if value in FAILED_STATUSES:
        return "failed"
    return "pending"


def parse_amount_to_subunit(raw_amount: Any) -> int | None:
    """Convert a KutanaPay major-unit amount to pesewas for the ledger.

    Rounded rather than truncated: ``0.29 * 100`` is ``28.999999999999996`` in
    IEEE 754, and ``int()`` on that records 28 -- under-counting the customer's
    payment by a pesewa and failing the amount check on a perfectly good
    payment. (0.57, 1.13 and 1.15 behave the same way; 12.34, which the retired
    iPay module cited, does not.)
    """
    if raw_amount is None:
        return None
    try:
        return int(round(float(raw_amount) * 100))
    except (TypeError, ValueError):
        return None
