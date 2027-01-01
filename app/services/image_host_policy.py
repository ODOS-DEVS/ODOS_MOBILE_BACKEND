"""Where a merchandising image is allowed to come from.

The homepage was serving a campaign banner hotlinked from
`imgs.search.brave.com` -- a *search proxy* URL, wrapping a
`img.magnific.com/premium-photo/...` stock photo. Three separate problems in
one string:

  - It is somebody else's bandwidth, and a proxy URL that can change or stop
    resolving without notice. The homepage banner then renders as nothing.
  - The path says `premium-photo`, so it is very likely a licensed stock image
    being served commercially without a licence. That is a legal exposure, not
    a performance note.
  - It bypasses Cloudinary, so it is never resized or re-encoded -- the
    homepage ships a full-size image whatever the viewport.

Nothing stopped it: the column is a 500-character string, the only validator
strips whitespace, and a custom Next.js image loader means `remotePatterns`
never ran either. An admin pasted a URL from a search results page and the site
took it.

So an image URL now has to be ours. Uploads already go to Cloudinary, which is
the normal path and is unaffected; this only refuses a hand-pasted foreign URL.
Relative paths are allowed so bundled assets keep working.
"""

from __future__ import annotations

from urllib.parse import urlparse

#: Hosts a merchandising image may be served from, before object storage is
#: taken into account. See `allowed_image_hosts()`, which is what callers want.
_STATIC_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "res.cloudinary.com",
        "odos.market",
        "www.odos.market",
        "staging.odos.market",
    }
)


def allowed_image_hosts() -> frozenset[str]:
    """The static hosts, plus whichever object store this environment uploads to.

    The static list above is Cloudinary and the ODOS domains. That was complete
    while Cloudinary was the only place an upload could land -- and it silently
    stops being complete the moment `S3_*` is configured, because
    `object_storage.public_url()` then issues URLs on the bucket's host and
    nothing here knows about it.

    The effect is not a rejected upload. The upload succeeds, the URL is stored,
    and the image simply never renders: the website mirrors this list in
    `libs/image-host.ts` and falls back to generated artwork for anything it
    does not recognise. So the catalogue would quietly lose every photograph
    while reporting no error anywhere.

    Found exactly that way -- four products uploaded to a local S3 endpoint,
    stored fine, and displayed as coloured tiles with the product's initials.

    Deriving the host from the configured base URL rather than hardcoding it
    means this tracks whatever bucket an environment actually uses, including
    the Contabo one production is headed for.
    """
    from app.core.config import settings

    base = (settings.s3_public_base_url or "").strip()
    if not base:
        return _STATIC_ALLOWED_HOSTS

    host = (urlparse(base if "//" in base else f"//{base}", scheme="https").hostname or "").lower()
    if not host:
        return _STATIC_ALLOWED_HOSTS
    return _STATIC_ALLOWED_HOSTS | {host}


#: Backwards-compatible alias. Prefer `allowed_image_hosts()`, which includes
#: the object-storage host; this constant cannot, because it is evaluated at
#: import time and settings may not be loaded yet.
ALLOWED_IMAGE_HOSTS = _STATIC_ALLOWED_HOSTS


class DisallowedImageHost(ValueError):
    """Raised when an image URL points somewhere we do not control."""


def validate_image_url(value: str | None) -> str | None:
    """Return the URL unchanged, or raise if its host is not ours.

    `None` and relative paths pass: the first means "no image", and the second
    is an asset shipped with the app.
    """
    if value is None:
        return None

    url = value.strip()
    if not url:
        return None

    # A path, not a host. Bundled assets look like this.
    if url.startswith("/") and not url.startswith("//"):
        return url

    parsed = urlparse(url if "//" in url else f"//{url}", scheme="https")
    host = (parsed.hostname or "").lower()

    # The allowlist is consulted BEFORE the "looks like an address" heuristic
    # below. A host this environment is configured to upload to is an address by
    # definition, whatever shape it has -- and the obvious such host, `localhost`,
    # has no dot in it. Checked the other way round, a local or internal object
    # store is rejected as a typo and every uploaded image silently falls back to
    # placeholder artwork.
    if host in allowed_image_hosts():
        return url

    # No host, or a "host" with no dot in it -- that is a typo, not an address,
    # and saying "not hosted on example" about it reads like nonsense.
    if not host or "." not in host:
        raise DisallowedImageHost("That does not look like an image address.")

    raise DisallowedImageHost(
        f"This image is hosted on {host}, not on ODOS. Clear the image link "
        "box and upload the picture instead. A link to somebody else's copy "
        "can stop working at any time, and if it came from a stock photo site "
        "we have no licence to use it."
    )


def own_picture(url: str | None) -> str | None:
    """The address if it is ours, else nothing.

    For pictures people name themselves and others see: somebody else's address
    would report everyone who looked, and could change after we checked it.
    """
    try:
        return validate_image_url(url)
    except DisallowedImageHost:
        return None
