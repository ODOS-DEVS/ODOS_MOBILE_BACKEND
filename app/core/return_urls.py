"""Where ODOS is willing to send a browser after a payment.

`GET /api/payments/paystack/redirect?return_url=...` is an unauthenticated
bounce page: the gateway sends the shopper there, and it forwards them to the
`return_url` the checkout was started with. Before SEC-003 it forwarded to
*any* absolute URL, and copied every other query parameter onto it, which made
a trusted ODOS link a phishing redirector that also leaked whatever was in the
query string to the destination host.

A return URL is now accepted only when it points back at ODOS itself:

  * an http(s) URL whose origin is one this deployment already trusts -- the
    CORS origins (the web app and admin dev/prod origins), `STOREFRONT_URL`
    and `ADMIN_PANEL_URL`;
  * the mobile app's own deep-link scheme (`odosmobileexpo://...`);
  * Expo Go's `exp://` / `exps://` development links, outside production only
    (`Linking.createURL` produces these when the app runs in Expo Go).

Anything else falls back to the storefront's `/payment/return` page, which
knows how to finish an order or wallet payment from the reference alone.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from app.core.config import settings

#: The mobile app's registered scheme (`odos-mobile-expo/app.json`).
APP_SCHEMES: frozenset[str] = frozenset({"odosmobileexpo"})

#: Expo Go development deep links. Allowed only outside production: in
#: production a link that opens Expo Go is never ours.
DEV_APP_SCHEMES: frozenset[str] = frozenset({"exp", "exps"})

#: Query parameters the gateway appends to the bounce URL and that the
#: destination needs (Paystack adds `reference` and `trxref`). Nothing else on
#: the bounce URL is forwarded.
FORWARDED_GATEWAY_PARAMS: tuple[str, ...] = ("reference", "trxref")


def _origin(url: str) -> str | None:
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    default_port = 443 if parts.scheme == "https" else 80
    try:
        port = parts.port or default_port
    except ValueError:
        return None
    return f"{parts.scheme}://{parts.hostname.lower()}:{port}"


def trusted_web_origins() -> frozenset[str]:
    candidates = [*settings.cors_origin_list, settings.storefront_url, settings.admin_panel_url]
    return frozenset(origin for origin in (_origin(c) for c in candidates if c) if origin)


def default_return_url() -> str:
    return settings.storefront_url.rstrip("/") + "/payment/return"


def is_allowed_return_url(url: str | None) -> bool:
    if not url or len(url) > 2000:
        return False
    # Control characters and backslashes are how "looks like our host" URLs
    # are made to resolve somewhere else in a browser (`https:\\evil.com`,
    # `https://odos.market\t@evil.com`). Nothing legitimate carries them.
    if any(ch in url for ch in ("\\", "\r", "\n", "\t", "\x00")) or url != url.strip():
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    scheme = parts.scheme.lower()
    if scheme in APP_SCHEMES:
        return True
    if scheme in DEV_APP_SCHEMES:
        return not settings.environment_is_production
    if scheme not in ("http", "https"):
        return False
    # Userinfo (`https://odos.market@evil.com`) is refused outright rather
    # than parsed around.
    if parts.username is not None or parts.password is not None:
        return False
    origin = _origin(url)
    return origin is not None and origin in trusted_web_origins()


def safe_return_url(url: str | None) -> str:
    """`url` when it points back at ODOS, else the storefront's return page."""
    return url if is_allowed_return_url(url) else default_return_url()


def client_return_url(url: str | None, fallback: str) -> str:
    """The client's requested return URL, if it is one of ours.

    Applied where a checkout is created, so the URL stored on the transaction
    and handed to the gateway -- which redirects there directly for KutanaPay
    and the simulator -- is already safe. `fallback` is the app deep link used
    when the client names none; a URL that is named but not ours gets the web
    return page instead, since the client was evidently not the app.
    """
    if not url:
        return fallback
    return safe_return_url(url)
