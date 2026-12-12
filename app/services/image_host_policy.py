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

#: Hosts a merchandising image may be served from.
ALLOWED_IMAGE_HOSTS: frozenset[str] = frozenset(
    {
        "res.cloudinary.com",
        "odos.market",
        "www.odos.market",
        "staging.odos.market",
    }
)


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

    # No host, or a "host" with no dot in it -- that is a typo, not an address,
    # and saying "not hosted on example" about it reads like nonsense.
    if not host or "." not in host:
        raise DisallowedImageHost("That does not look like an image address.")

    if host in ALLOWED_IMAGE_HOSTS:
        return url

    raise DisallowedImageHost(
        f"Images have to be hosted on ODOS, not on {host}. "
        "Upload the image instead of pasting a link to one -- a link to "
        "somebody else's copy can stop working at any time, and if it came "
        "from a stock photo site we have no licence to use it."
    )
