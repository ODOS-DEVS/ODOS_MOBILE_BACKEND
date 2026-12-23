"""URL rules for Resources content.

Everything an administrator types into a resource that becomes a link, an
image source or a video frame passes through here. Two shapes are allowed:

* ``https://`` with a host, and
* a site-relative path (``/seller/vouchers``) — but never ``//host`` or
  ``/\\host``, which browsers treat as a different origin.

Anything else — ``javascript:``, ``data:``, ``http:``, ``vbscript:``, bare
words — is refused at the API, so the web never has to sanitise it.

YouTube and Vimeo page links are converted to their privacy-friendly embed
URLs here, from a parsed id, so an embed URL is always one this module built
and never something pasted.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

_CONTROL_OR_SPACE = re.compile(r"[\x00-\x20\x7f]")
_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_VIMEO_ID = re.compile(r"^\d{1,12}$")
_VIMEO_HASH = re.compile(r"^[A-Za-z0-9]{6,20}$")

YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
    "www.youtube-nocookie.com",
    "youtube-nocookie.com",
}
VIMEO_HOSTS = {"vimeo.com", "www.vimeo.com", "player.vimeo.com"}

VIDEO_FILE_SUFFIXES = (".mp4", ".mov", ".m4v", ".webm", ".m3u8")


def check_safe_url(value: str, *, allow_relative: bool = True, label: str = "Link") -> str:
    """Return the cleaned URL or raise ValueError with a sentence an admin can act on."""
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError(f"{label} cannot be blank.")
    if _CONTROL_OR_SPACE.search(cleaned):
        raise ValueError(f"{label} cannot contain spaces or control characters.")

    if cleaned.startswith("/"):
        if not allow_relative:
            raise ValueError(f"{label} must be a full https:// address.")
        if cleaned.startswith("//") or cleaned.startswith("/\\"):
            raise ValueError(f"{label} must be an https:// address or a path on this site.")
        return cleaned

    parts = urlsplit(cleaned)
    if parts.scheme.lower() != "https" or not parts.hostname:
        if allow_relative:
            raise ValueError(
                f"{label} must start with https:// or be a path on this site such as /stores."
            )
        raise ValueError(f"{label} must start with https://.")
    if parts.username or parts.password:
        raise ValueError(f"{label} cannot contain a username or password.")
    return cleaned


def youtube_id(url: str) -> str | None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in YOUTUBE_HOSTS:
        return None
    candidate: str | None = None
    segments = [segment for segment in parts.path.split("/") if segment]
    if host == "youtu.be":
        candidate = segments[0] if segments else None
    elif segments and segments[0] == "watch":
        candidate = (parse_qs(parts.query).get("v") or [None])[0]
    elif len(segments) >= 2 and segments[0] in {"embed", "shorts", "live", "v"}:
        candidate = segments[1]
    if candidate and _YOUTUBE_ID.match(candidate):
        return candidate
    return None


def vimeo_ids(url: str) -> tuple[str, str | None] | None:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host not in VIMEO_HOSTS:
        return None
    segments = [segment for segment in parts.path.split("/") if segment]
    if host == "player.vimeo.com":
        if len(segments) >= 2 and segments[0] == "video" and _VIMEO_ID.match(segments[1]):
            unlisted = (parse_qs(parts.query).get("h") or [None])[0]
            return segments[1], unlisted if unlisted and _VIMEO_HASH.match(unlisted) else None
        return None
    numeric = [segment for segment in segments if _VIMEO_ID.match(segment)]
    if not numeric:
        return None
    video_id = numeric[-1] if segments and segments[-1] == numeric[-1] else numeric[0]
    position = segments.index(video_id)
    unlisted = segments[position + 1] if position + 1 < len(segments) else None
    if unlisted and not _VIMEO_HASH.match(unlisted):
        unlisted = None
    return video_id, unlisted


def resolve_video(url: str, provider: str | None) -> tuple[str, str, str | None]:
    """Validate a video URL and return ``(provider, url, embed_url)``.

    YouTube and Vimeo are recognised from the URL itself, whatever provider
    the admin picked, because the URL is what will actually play.
    """
    cleaned = check_safe_url(url, allow_relative=False, label="Video URL")

    found_youtube = youtube_id(cleaned)
    if found_youtube:
        return "youtube", cleaned, f"https://www.youtube-nocookie.com/embed/{found_youtube}"

    found_vimeo = vimeo_ids(cleaned)
    if found_vimeo:
        video_id, unlisted = found_vimeo
        embed = f"https://player.vimeo.com/video/{video_id}"
        if unlisted:
            embed += f"?h={unlisted}"
        return "vimeo", cleaned, embed

    host = (urlsplit(cleaned).hostname or "").lower()
    if host in YOUTUBE_HOSTS or host in VIMEO_HOSTS or provider in {"youtube", "vimeo"}:
        raise ValueError(
            "That doesn't look like a YouTube or Vimeo video link. Paste the address of the "
            "video page, for example https://www.youtube.com/watch?v=… or https://vimeo.com/123456."
        )

    path = cleaned.split("?", 1)[0].split("#", 1)[0].lower()
    if not path.endswith(VIDEO_FILE_SUFFIXES):
        raise ValueError(
            "Use a YouTube or Vimeo link, upload a video, or link directly to a video file "
            f"({', '.join(VIDEO_FILE_SUFFIXES)})."
        )
    resolved_provider = provider if provider in {"cloudinary", "file"} else (
        "cloudinary" if host.endswith("cloudinary.com") else "file"
    )
    return resolved_provider, cleaned, None
