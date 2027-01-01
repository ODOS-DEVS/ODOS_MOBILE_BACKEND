import asyncio
import hashlib
import logging
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from fastapi import HTTPException, UploadFile, status

from app.core.config import settings
from app.services import object_storage
from app.services.image_privacy import without_hidden_details
from app.services.image_validation import (
    ImageRejected,
    ensure_safe_image_dimensions,
    safe_upload_filename,
)
from app.services.image_variants import VARIANT_WIDTHS, VariantError, build_variants

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_CONTENT_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}

# The client-supplied Content-Type header is just a label — a direct API call
# (bypassing the mobile app entirely) can set it to whatever it likes. Check
# the actual file signature so an upload claiming to be a JPEG can't smuggle
# arbitrary bytes (HTML, SVG-with-script, etc.) past that check.
_IMAGE_MAGIC_BYTES: dict[str, tuple[bytes, ...]] = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/webp": (b"RIFF",),  # WEBP is also checked at offset 8 below
}


def _matches_declared_image_type(content_type: str, file_bytes: bytes) -> bool:
    signatures = _IMAGE_MAGIC_BYTES.get(content_type)
    if not signatures:
        return False
    if not any(file_bytes.startswith(sig) for sig in signatures):
        return False
    if content_type == "image/webp":
        return file_bytes[8:12] == b"WEBP"
    return True

# Server-side backstop — the mobile client caps picks below this, but that's a
# client-side convenience only. Without this, a direct API call (bypassing the app)
# could upload an arbitrarily large file with nothing to stop it.
#
# Raised from 10MB when the clients stopped pre-compressing. A true phone
# original is several megabytes and is now the platform's quality ceiling:
# every delivered size is derived from this file by Cloudinary, so rejecting
# it here would put the old downscaled-and-re-encoded pipeline back.
MAX_IMAGE_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_CHAT_AUDIO_BYTES = 8 * 1024 * 1024
MAX_CHAT_DOCUMENT_BYTES = 15 * 1024 * 1024

# A single request may carry at most this many images. Each one costs a
# Cloudinary round trip and up to MAX_IMAGE_UPLOAD_BYTES of memory.
MAX_IMAGES_PER_REQUEST = 10

#: How many images are stored at once by `save_image_uploads`. Bounded because
#: each in-flight image holds its bytes plus its variants in memory.
CONCURRENT_IMAGE_UPLOADS = 4

#: Per-request timeout talking to the storage provider. Was 30s, which a single
#: large photo on a slow link could exceed — and because one failure aborts the
#: whole product, that turned an occasional slow upload into "the product did
#: not save".
STORAGE_REQUEST_TIMEOUT_SECONDS = 90

_READ_CHUNK_BYTES = 1024 * 1024

UPLOAD_FAILED = "We couldn't store that file right now. Please try again."
DOCUMENT_UNAVAILABLE = "We couldn't open that document right now."

_AUDIO_SIGNATURES: tuple[tuple[int, bytes], ...] = (
    (4, b"ftyp"),  # m4a / mp4 / aac in an MP4 container
    (0, b"RIFF"),  # wav
    (0, b"\x1a\x45\xdf\xa3"),  # webm / matroska
    (0, b"ID3"),  # mp3 with tag
    (0, b"\xff\xfb"),  # mp3 frame sync
    (0, b"\xff\xf3"),
    (0, b"\xff\xf1"),  # aac ADTS
    (0, b"\xff\xf9"),
)

_DOCUMENT_EXTENSIONS = {
    "application/pdf": ".pdf",
    "application/msword": ".doc",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "text/plain": ".txt",
}

_ZIP_MAGIC = (b"PK\x03\x04",)
_OLE_MAGIC = (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",)


def _looks_like_audio(file_bytes: bytes) -> bool:
    return any(file_bytes[offset : offset + len(sig)] == sig for offset, sig in _AUDIO_SIGNATURES)


async def _read_upload_capped(upload: UploadFile, limit: int, too_large_detail: str) -> bytes:
    """Read an upload without ever buffering more than `limit` bytes (+1 chunk)."""
    declared = getattr(upload, "size", None)
    if declared is not None and declared > limit:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=too_large_detail)

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=too_large_detail)
        chunks.append(chunk)
    return b"".join(chunks)


ALLOWED_CHAT_AUDIO_CONTENT_TYPES = {
    "audio/m4a",
    "audio/mp4",
    "audio/x-m4a",
    "audio/aac",
    "audio/wav",
    "audio/webm",
    "audio/mpeg",
}
ALLOWED_CHAT_DOCUMENT_CONTENT_TYPES = {
    "application/pdf": (b"%PDF",),
    "application/msword": _OLE_MAGIC,
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": _ZIP_MAGIC,
    "application/vnd.ms-excel": _OLE_MAGIC,
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": _ZIP_MAGIC,
    "text/plain": (),  # no signature; checked for NUL bytes instead
}

UPLOAD_TARGETS = {
    "products": {"asset_folder": "odos/products"},
    "stores/logo": {"asset_folder": "odos/stores/logos"},
    "stores/banner": {"asset_folder": "odos/stores/banners"},
    "stores/shop": {"asset_folder": "odos/stores/shop"},
    "categories": {"asset_folder": "odos/categories"},
    "markets": {"asset_folder": "odos/markets"},
    "users/avatars": {"asset_folder": "odos/users/avatars"},
    "vendors/applications": {"asset_folder": "odos/vendors/applications"},
    "vendors/applications/logo": {"asset_folder": "odos/vendors/applications/logo"},
    "vendors/applications/banner": {"asset_folder": "odos/vendors/applications/banner"},
    "vendors/applications/shop": {"asset_folder": "odos/vendors/applications/shop"},
    "chat/attachments": {"asset_folder": "odos/chat/attachments"},
    "guides/videos": {"asset_folder": "odos/guides/videos"},
    "resources/videos": {"asset_folder": "odos/resources/videos"},
    "resources/images": {"asset_folder": "odos/resources/images"},
}

GUIDE_VIDEO_FOLDER = "guides/videos"


def _require_cloudinary_configuration() -> None:
    if settings.cloudinary_is_configured:
        return

    logger.error("An upload was refused: neither object storage nor Cloudinary is configured.")
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Photos and files can't be uploaded right now. Please try again later.",
    )


def _require_storage_configuration() -> None:
    if settings.s3_is_configured:
        return
    _require_cloudinary_configuration()


def image_variant_url(url: str | None, width: int) -> str | None:
    """URL of the `width`-pixel rendition of an image stored in object storage.

    Falls back to the URL itself for anything we did not generate variants for
    (Cloudinary URLs, external avatars, legacy rows), so callers can apply it
    to any image URL unconditionally."""
    if not url or width not in VARIANT_WIDTHS:
        return url
    if object_storage.key_from_url(url) is None or "/original." not in url:
        return url
    head, _, _ = url.rpartition("/original.")
    return f"{head}/w{width}.webp"


def _store_image_set(
    file_bytes: bytes, content_type: str, extension: str, asset_folder: str
) -> str:
    """Write the original plus resized WebP variants. Blocking; run in a thread.

    The original is stored untouched so nothing ever has to be re-derived from
    a lossy copy. Everything lands under one uuid directory so a delete is a
    single prefix removal and a half-finished upload can be cleaned up."""
    variants = build_variants(file_bytes)
    prefix = f"{asset_folder}/{uuid.uuid4().hex}/"
    original_key = f"{prefix}original{extension}"
    try:
        object_storage.put_object(original_key, file_bytes, content_type)
        for width, data in variants.items():
            object_storage.put_object(f"{prefix}w{width}.webp", data, "image/webp")
    except Exception:
        logger.exception("Object storage upload failed for %s", prefix)
        try:
            object_storage.delete_prefix(prefix)
        except Exception:
            logger.warning("Could not clean up partial upload %s", prefix, exc_info=True)
        raise
    return object_storage.public_url(original_key)


def _cloudinary_upload_url() -> str:
    return (
        f"https://api.cloudinary.com/v1_1/"
        f"{settings.cloudinary_cloud_name.strip()}/image/upload"
    )


def _cloudinary_destroy_url() -> str:
    return (
        f"https://api.cloudinary.com/v1_1/"
        f"{settings.cloudinary_cloud_name.strip()}/image/destroy"
    )


def _resolve_target(folder: str) -> dict[str, str]:
    target = UPLOAD_TARGETS.get(folder)
    if target:
        return target

    normalized_folder = folder.strip().strip("/")
    return {
        "asset_folder": f"odos/{normalized_folder}",
    }


def _sign_cloudinary_payload(payload: dict[str, str]) -> str:
    filtered_items = {
        key: value
        for key, value in payload.items()
        if value not in (None, "", [], {})
        and key not in {"file", "api_key", "resource_type", "signature"}
    }
    payload_to_sign = "&".join(
        f"{key}={filtered_items[key]}" for key in sorted(filtered_items)
    )
    return hashlib.sha1(
        f"{payload_to_sign}{settings.cloudinary_api_secret}".encode()
    ).hexdigest()


def _cloudinary_public_id_from_url(file_url: str | None) -> str | None:
    if not file_url or "res.cloudinary.com" not in file_url:
        return None

    parsed_url = urlparse(file_url)
    path_parts = [segment for segment in parsed_url.path.split("/") if segment]
    if "upload" not in path_parts:
        return None

    upload_index = path_parts.index("upload")
    public_segments = path_parts[upload_index + 1 :]
    if not public_segments:
        return None

    while public_segments and (
        public_segments[0].startswith("v") and public_segments[0][1:].isdigit()
    ):
        public_segments = public_segments[1:]

    if not public_segments:
        return None

    public_id_with_extension = "/".join(public_segments)
    public_id = str(Path(public_id_with_extension).with_suffix(""))
    return public_id or None


def _cloudinary_request_error(response: requests.Response) -> HTTPException:
    try:
        payload = response.json()
        detail = payload.get("error", {}).get("message") or payload.get("message")
    except ValueError:
        detail = response.text.strip() or "Cloudinary request failed."

    # Their words can quote the folder and the signed request, so they stay here.
    logger.warning("Cloudinary refused an upload (%s): %s", response.status_code, str(detail)[:300])
    return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=UPLOAD_FAILED)


async def _post_to_cloudinary(url: str, *, failed: str = UPLOAD_FAILED, **request: Any) -> requests.Response:
    """A connection that drops or takes too long is an answer to try again, not a fault of ours."""
    try:
        return await asyncio.to_thread(requests.post, url, timeout=STORAGE_REQUEST_TIMEOUT_SECONDS, **request)
    except requests.RequestException as exc:
        logger.warning("Cloudinary could not be reached: %s", type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=failed) from exc


async def save_image_upload(upload: UploadFile, folder: str) -> str:
    _require_storage_configuration()

    content_type = upload.content_type or ""
    extension = ALLOWED_IMAGE_CONTENT_TYPES.get(content_type)
    if not extension:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only JPG, PNG, and WEBP images are supported.",
        )

    file_bytes = await _read_upload_capped(
        upload,
        MAX_IMAGE_UPLOAD_BYTES,
        f"Images must be {MAX_IMAGE_UPLOAD_BYTES // (1024 * 1024)}MB or smaller.",
    )
    if not file_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The uploaded image was empty.",
        )
    if not _matches_declared_image_type(content_type, file_bytes):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That file doesn't look like a valid image. Try a different file.",
        )
    # Byte size alone cannot catch a decompression bomb: a 30000x30000 PNG of
    # flat colour is a few hundred kilobytes on the wire and gigabytes once
    # decoded. Dimensions are read from the header, before any decoder sees it.
    try:
        ensure_safe_image_dimensions(content_type, file_bytes)
    except ImageRejected as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    file_bytes = await asyncio.to_thread(without_hidden_details, content_type, file_bytes)
    target = _resolve_target(folder)

    if settings.s3_is_configured:
        try:
            return await asyncio.to_thread(
                _store_image_set, file_bytes, content_type, extension, target["asset_folder"]
            )
        except VariantError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That image appears to be corrupt. Try exporting it again.",
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="We couldn't store that image right now. Please try again.",
            ) from exc

    timestamp = str(int(time.time()))
    upload_payload = {
        "timestamp": timestamp,
        "folder": target["asset_folder"],
    }

    response = await _post_to_cloudinary(
        _cloudinary_upload_url(),
        data={
            **upload_payload,
            "api_key": settings.cloudinary_api_key,
            "signature": _sign_cloudinary_payload(upload_payload),
        },
        files={
            "file": (
                safe_upload_filename(upload.filename, extension),
                file_bytes,
                content_type,
            )
        },
    )

    if not response.ok:
        raise _cloudinary_request_error(response)

    payload = response.json()
    secure_url = payload.get("secure_url")
    if not secure_url:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=UPLOAD_FAILED,
        )

    return str(secure_url)


async def save_image_uploads(uploads: list[UploadFile] | None, *, folder: str) -> list[str]:
    """Store several images, concurrently, preserving the caller's order.

    This used to be a plain `for` loop, and that is part of why a vendor could
    save a product with one photo but not with four. On the S3 path each image
    costs a decode plus four writes (the original and three variants); on
    Cloudinary it is one upload that the CDN derives sizes from. Either way it
    measured at roughly eight seconds for a 1.4MB photo, so four took over
    thirty seconds in series — and the picker sends phone originals, which are
    several times larger. Anything in front of the API with a thirty- or
    sixty-second idle timeout cut the request off, and the vendor saw a
    failure with no product created.

    Running them together turns "slowest sum" into "slowest single", which is
    what keeps the request inside those limits. `gather` preserves input order,
    so `image_urls[0]` is still the photo the vendor put first and still
    becomes the primary image.

    Concurrency is bounded because each task holds an image in memory and the
    decode pool is only two slots wide; letting ten large photos decode at once
    is how you turn a slow request into an out-of-memory one.
    """
    if not uploads:
        return []
    if len(uploads) > MAX_IMAGES_PER_REQUEST:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"You can upload at most {MAX_IMAGES_PER_REQUEST} images at a time.",
        )

    limit = asyncio.Semaphore(CONCURRENT_IMAGE_UPLOADS)

    async def store(upload: UploadFile) -> str:
        async with limit:
            return await save_image_upload(upload, folder=folder)

    return list(await asyncio.gather(*(store(upload) for upload in uploads)))


async def _upload_raw_to_cloudinary(
    file_bytes: bytes,
    filename: str,
    content_type: str,
    *,
    resource_type: str,
    folder: str,
) -> str:
    _require_storage_configuration()

    target = _resolve_target(folder)

    if settings.s3_is_configured:
        key = f"{target['asset_folder']}/{uuid.uuid4().hex}/{filename}"
        # Documents are downloads, never rendered in the browser: a public
        # bucket serving user-supplied text/PDF inline is an XSS surface.
        disposition = f'attachment; filename="{filename}"' if resource_type == "raw" else None
        try:
            await asyncio.to_thread(
                object_storage.put_object,
                key,
                file_bytes,
                content_type,
                content_disposition=disposition,
            )
        except Exception as exc:
            logger.exception("Object storage upload failed for %s", key)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="We couldn't store that file right now. Please try again.",
            ) from exc
        return object_storage.public_url(key)

    timestamp = str(int(time.time()))
    upload_payload = {
        "timestamp": timestamp,
        "folder": target["asset_folder"],
    }

    response = await _post_to_cloudinary(
        f"https://api.cloudinary.com/v1_1/{settings.cloudinary_cloud_name.strip()}/{resource_type}/upload",
        data={
            **upload_payload,
            "api_key": settings.cloudinary_api_key,
            "signature": _sign_cloudinary_payload(upload_payload),
        },
        files={"file": (filename, file_bytes, content_type)},
    )

    if not response.ok:
        raise _cloudinary_request_error(response)

    payload = response.json()
    secure_url = payload.get("secure_url")
    if not secure_url:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=UPLOAD_FAILED,
        )
    return str(secure_url)


# --------------------------------------------------------------------------
# Documents nobody should be able to read by having seen a link
#
# Everything else here is served from a public URL, which is right for a product
# photo and wrong for a business certificate: it carries a registered name and
# number, and a URL that leaks stays readable forever.
#
# These upload with Cloudinary's `type=authenticated`, which was checked against
# the real API rather than assumed. An authenticated asset returns 401 on the URL
# Cloudinary itself hands back, on the unsigned path, and on a hand-signed
# delivery URL. The only way in is the signed download API, so a document is
# fetched server-side and streamed to an admin who has already passed our own
# auth. No publicly reachable address for it is ever created.
# --------------------------------------------------------------------------

#: What a certificate may be. Photographing a document with a phone is the
#: common case in Ghana; a PDF from the Registrar General is the other.
ALLOWED_DOCUMENT_CONTENT_TYPES: dict[str, tuple[bytes, ...] | None] = {
    "application/pdf": (b"%PDF",),
    "image/jpeg": None,
    "image/png": None,
    "image/webp": None,
}

MAX_DOCUMENT_UPLOAD_BYTES = 10 * 1024 * 1024

#: How long a fetched document stays retrievable at Cloudinary. Short because
#: the backend streams it immediately; nothing holds the URL.
_DOCUMENT_DOWNLOAD_TTL_SECONDS = 120


async def save_private_document_upload(upload: UploadFile, folder: str) -> str:
    """Store a sensitive document and return its storage key, never a URL.

    The key is what goes in the database. Turning it back into bytes requires
    this module and our credentials, so reading a certificate is an authorised
    request rather than anyone who has ever seen the link.
    """
    _require_storage_configuration()

    content_type = (upload.content_type or "").split(";")[0].strip().lower()
    if content_type not in ALLOWED_DOCUMENT_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A certificate must be a PDF, JPG, PNG or WEBP file.",
        )

    file_bytes = await _read_upload_capped(
        upload,
        MAX_DOCUMENT_UPLOAD_BYTES,
        f"Certificates must be {MAX_DOCUMENT_UPLOAD_BYTES // (1024 * 1024)}MB or smaller.",
    )
    if not file_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The uploaded file was empty.",
        )

    # The declared type is the uploader's claim. Images go through the already
    # audited checks -- magic bytes plus a dimension cap, because a 30000x30000
    # PNG of flat colour is small on the wire and gigabytes once decoded.
    if content_type.startswith("image/"):
        if not _matches_declared_image_type(content_type, file_bytes):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That file doesn't look like a valid image. Try a different file.",
            )
        try:
            ensure_safe_image_dimensions(content_type, file_bytes)
        except ImageRejected as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    else:
        magic = ALLOWED_DOCUMENT_CONTENT_TYPES[content_type]
        if magic and not file_bytes.startswith(magic):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That file doesn't look like a valid PDF. Try a different file.",
            )

    filename = safe_upload_filename(upload.filename, _document_extension(content_type))
    return await store_private_file(file_bytes, filename, content_type, folder)


async def store_private_file(file_bytes: bytes, filename: str, content_type: str, folder: str) -> str:
    """Keep a file nobody can open by link, and return its storage key.

    Checks nothing about the contents: the caller has decided the file may be
    kept, and `filename` has been through `safe_upload_filename`.
    """
    _require_storage_configuration()
    target = _resolve_target(folder)

    if settings.s3_is_configured:
        key = f"{target['asset_folder']}/{uuid.uuid4().hex}/{filename}"
        try:
            await asyncio.to_thread(
                object_storage.put_private_object,
                key,
                file_bytes,
                content_type,
                content_disposition=f'attachment; filename="{filename}"',
            )
        except Exception as exc:
            logger.exception("Private document upload failed for %s", key)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="We couldn't store that file right now. Please try again.",
            ) from exc
        return f"s3:{key}"

    timestamp = str(int(time.time()))
    upload_payload = {
        "timestamp": timestamp,
        "folder": target["asset_folder"],
        # The whole point. Checked against the live API: the asset is then 401
        # on every delivery URL, including the one Cloudinary returns.
        "type": "authenticated",
    }
    response = await _post_to_cloudinary(
        f"https://api.cloudinary.com/v1_1/{settings.cloudinary_cloud_name.strip()}/raw/upload",
        data={
            **upload_payload,
            "api_key": settings.cloudinary_api_key,
            "signature": _sign_cloudinary_payload(upload_payload),
        },
        files={"file": (filename, file_bytes, content_type)},
    )
    if not response.ok:
        raise _cloudinary_request_error(response)

    public_id = response.json().get("public_id")
    if not public_id:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=UPLOAD_FAILED,
        )
    return f"cloudinary:{public_id}"


def _document_extension(content_type: str) -> str:
    return {
        "application/pdf": ".pdf",
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/webp": ".webp",
    }[content_type]


def remove_private_document(storage_key: str | None) -> None:
    """Destroy a document saved by save_private_document_upload. A failure is
    logged, never raised: the caller has already let go of the key."""
    key = (storage_key or "").strip()
    try:
        if key.startswith("s3:"):
            directory, separator, _ = key[len("s3:") :].rpartition("/")
            if separator:
                object_storage.delete_prefix(f"{directory}/")
        elif key.startswith("cloudinary:"):
            payload = {
                "public_id": key[len("cloudinary:") :],
                "timestamp": str(int(time.time())),
                "type": "authenticated",
            }
            requests.post(
                _cloudinary_destroy_url().replace("/image/destroy", "/raw/destroy"),
                data={
                    **payload,
                    "api_key": settings.cloudinary_api_key,
                    "signature": _sign_cloudinary_payload(payload),
                },
                timeout=STORAGE_REQUEST_TIMEOUT_SECONDS,
            ).raise_for_status()
    except Exception as exc:
        # The type only: a key names the person it belonged to.
        logger.warning("A private document could not be deleted (%s)", type(exc).__name__)


async def fetch_private_document(storage_key: str) -> tuple[bytes, str]:
    """The document's bytes and content type, for streaming to an admin.

    Returns bytes rather than a URL on purpose: a URL handed to a browser
    outlives the request and can be forwarded, and the reason this document is
    stored privately is that it should not be forwardable.
    """
    key = (storage_key or "").strip()
    if not key:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No document is on file.",
        )

    if key.startswith("s3:"):
        object_key = key[len("s3:") :]
        try:
            body, content_type = await asyncio.to_thread(
                object_storage.get_object, object_key
            )
        except Exception as exc:
            logger.exception("Could not read private document %s", object_key)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=DOCUMENT_UNAVAILABLE,
            ) from exc
        return body, content_type

    if not key.startswith("cloudinary:"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No document is on file.",
        )

    public_id = key[len("cloudinary:") :]
    payload = {
        "public_id": public_id,
        "timestamp": str(int(time.time())),
        "expires_at": str(int(time.time()) + _DOCUMENT_DOWNLOAD_TTL_SECONDS),
        "type": "authenticated",
    }
    response = await _post_to_cloudinary(
        f"https://api.cloudinary.com/v1_1/{settings.cloudinary_cloud_name.strip()}/raw/download",
        failed=DOCUMENT_UNAVAILABLE,
        data={
            **payload,
            "api_key": settings.cloudinary_api_key,
            "signature": _sign_cloudinary_payload(payload),
        },
    )
    if response.status_code == 404:
        # A key with nothing behind it is a missing document, not a broken
        # upstream. Reported as such so an admin is told the certificate is gone
        # rather than being invited to retry forever.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="That document is no longer on file.",
        )
    if not response.ok:
        logger.warning(
            "Cloudinary refused a document download (HTTP %s)", response.status_code
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=DOCUMENT_UNAVAILABLE,
        )

    content_type = response.headers.get("content-type", "application/octet-stream")
    return response.content, content_type.split(";")[0].strip()


async def save_chat_attachment_upload(
    upload: UploadFile, *, folder: str = "chat/attachments"
) -> tuple[str, str, str | None]:
    """Upload a chat attachment (image, voice note, or document) and
    classify it. Returns (secure_url, attachment_type, original_filename).

    Images are routed through the already-audited image path (magic-byte
    verified against the declared type). Audio and documents get a
    declared-content-type allowlist, a size cap, and — for documents where a
    signature is well known (PDF) — a magic-byte check too.

    `folder` is the storage destination. It defaults to the chat folder this
    was written for, so existing callers are unchanged; quotation threads and
    dispute evidence pass their own. The validation is the reason to share
    this rather than copy it -- a second implementation of "is this really a
    PDF" is a second place to get it wrong."""
    content_type = (upload.content_type or "").lower()

    if content_type in ALLOWED_IMAGE_CONTENT_TYPES:
        url = await save_image_upload(upload, folder=folder)
        return url, "image", None

    if content_type in ALLOWED_CHAT_AUDIO_CONTENT_TYPES:
        file_bytes = await _read_upload_capped(
            upload,
            MAX_CHAT_AUDIO_BYTES,
            f"Voice notes must be {MAX_CHAT_AUDIO_BYTES // (1024 * 1024)}MB or smaller.",
        )
        if not file_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That voice note was empty.",
            )
        if not _looks_like_audio(file_bytes):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That doesn't look like a valid voice note. Try recording again.",
            )
        url = await _upload_raw_to_cloudinary(
            file_bytes,
            safe_upload_filename(upload.filename, ".m4a"),
            content_type,
            resource_type="video",
            folder=folder,
        )
        return url, "audio", None

    if content_type in ALLOWED_CHAT_DOCUMENT_CONTENT_TYPES:
        signatures = ALLOWED_CHAT_DOCUMENT_CONTENT_TYPES[content_type]
        file_bytes = await _read_upload_capped(
            upload,
            MAX_CHAT_DOCUMENT_BYTES,
            f"Files must be {MAX_CHAT_DOCUMENT_BYTES // (1024 * 1024)}MB or smaller.",
        )
        if not file_bytes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That file was empty.",
            )
        if signatures:
            valid = any(file_bytes.startswith(sig) for sig in signatures)
        else:
            valid = b"\x00" not in file_bytes[:8192]
        if not valid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That file doesn't look valid. Try a different file.",
            )
        safe_name = safe_upload_filename(
            upload.filename, _DOCUMENT_EXTENSIONS.get(content_type, "")
        )
        url = await _upload_raw_to_cloudinary(
            file_bytes,
            safe_name,
            content_type,
            resource_type="raw",
            folder=folder,
        )
        return url, "file", safe_name

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="That file type isn't supported yet.",
    )


#: Hosts a social-sign-in avatar may be fetched from. Google serves profile
#: photos from `lh3`..`lh6.googleusercontent.com`; anything else is refused.
#: The URL reaches us partly from the client (`GoogleAuthRequest.picture_url`),
#: and the server fetches it, so without this list a caller could point the
#: API at an internal address -- `http://169.254.169.254/?googleusercontent.com`
#: satisfied the old substring check (SSRF hardening, see
#: docs/qa/security/fixes-round1.md).
AVATAR_SOURCE_HOST_SUFFIXES: tuple[str, ...] = (".googleusercontent.com",)

#: Connect and read timeouts for the avatar download, and a wall-clock cap
#: on the whole transfer so a slow-drip response cannot hold a worker.
AVATAR_FETCH_TIMEOUT = (4, 8)
AVATAR_FETCH_MAX_SECONDS = 12


def _is_allowed_avatar_host(host: str | None) -> bool:
    if not host:
        return False
    host = host.lower().rstrip(".")
    return any(host.endswith(suffix) for suffix in AVATAR_SOURCE_HOST_SUFFIXES)


def normalize_remote_avatar_url(url: str | None) -> str | None:
    """A Google profile-photo URL, normalised to 256px, or None.

    https only, an allow-listed host, no credentials and no port other than
    the default -- every one of those is a way to make a URL that reads as
    Google's resolve somewhere else.
    """
    if not url or not isinstance(url, str):
        return None

    cleaned = url.strip()
    if len(cleaned) > 2000 or any(ch in cleaned for ch in ("\\", "\r", "\n", "\t", "\x00", " ")):
        return None
    try:
        parsed = urlparse(cleaned)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    if port not in (None, 443):
        return None
    if not _is_allowed_avatar_host(parsed.hostname):
        return None

    if "=s" in cleaned:
        base = cleaned.split("=s", 1)[0]
        return f"{base}=s256-c"

    return cleaned


def _resolves_to_public_addresses(host: str) -> bool:
    """Every address `host` resolves to is a public unicast one.

    Checked immediately before the fetch, on top of the host allow-list, so a
    misconfigured or hostile DNS answer for an allow-listed name still cannot
    send the request to loopback, the private ranges, link-local (cloud
    metadata) or anything reserved.
    """
    import ipaddress
    import socket

    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    if not infos:
        return False
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if (
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_multicast
            or address.is_reserved
            or address.is_unspecified
            or not address.is_global
        ):
            return False
    return True


def is_google_avatar_url(url: str | None) -> bool:
    return bool(url and "googleusercontent.com" in url)


def is_managed_avatar_url(url: str | None) -> bool:
    if not url:
        return False
    cleaned = url.strip()
    return (
        "res.cloudinary.com" in cleaned
        or cleaned.startswith("/uploads")
        or object_storage.key_from_url(cleaned) is not None
    )


def import_avatar_from_url(source_url: str | None) -> str | None:
    normalized = normalize_remote_avatar_url(source_url)
    if not normalized:
        return None

    if not (settings.s3_is_configured or settings.cloudinary_is_configured):
        return normalized[:500]

    if not _resolves_to_public_addresses(urlparse(normalized).hostname or ""):
        logger.warning("avatar import refused: %s does not resolve to a public address", normalized[:120])
        return None

    try:
        # No redirects: a 30x is a way to leave the allow-listed host after
        # the checks above have passed.
        with requests.get(
            normalized, timeout=AVATAR_FETCH_TIMEOUT, stream=True, allow_redirects=False
        ) as download:
            if download.is_redirect or download.status_code != 200:
                return normalized[:500]
            content_type = (
                (download.headers.get("content-type") or "image/jpeg").split(";")[0].strip()
            )
            declared_length = download.headers.get("content-length")
            if declared_length and declared_length.isdigit() and int(declared_length) > MAX_IMAGE_UPLOAD_BYTES:
                return normalized[:500]
            started = time.monotonic()
            downloaded = bytearray()
            for chunk in download.iter_content(chunk_size=64 * 1024):
                downloaded.extend(chunk)
                if len(downloaded) > MAX_IMAGE_UPLOAD_BYTES:
                    return normalized[:500]
                if time.monotonic() - started > AVATAR_FETCH_MAX_SECONDS:
                    return normalized[:500]
    except requests.RequestException:
        return normalized[:500]

    extension = ALLOWED_IMAGE_CONTENT_TYPES.get(content_type)
    image_bytes = bytes(downloaded)
    if not extension or not _matches_declared_image_type(content_type, image_bytes):
        return normalized[:500]
    try:
        ensure_safe_image_dimensions(content_type, image_bytes)
    except ImageRejected:
        return normalized[:500]

    if settings.s3_is_configured:
        try:
            return _store_image_set(
                image_bytes, content_type, extension, _resolve_target("users/avatars")["asset_folder"]
            )
        except Exception:
            return normalized[:500]

    target = _resolve_target("users/avatars")
    timestamp = str(int(time.time()))
    upload_payload = {
        "timestamp": timestamp,
        "folder": target["asset_folder"],
    }

    try:
        response = requests.post(
            _cloudinary_upload_url(),
            data={
                **upload_payload,
                "api_key": settings.cloudinary_api_key,
                "signature": _sign_cloudinary_payload(upload_payload),
            },
            files={
                "file": (
                    f"google-avatar{extension}",
                    image_bytes,
                    content_type,
                )
            },
            timeout=STORAGE_REQUEST_TIMEOUT_SECONDS,
        )
    except requests.RequestException:
        return normalized[:500]

    if not response.ok:
        return normalized[:500]

    payload = response.json()
    secure_url = payload.get("secure_url")
    if not secure_url:
        return normalized[:500]

    return str(secure_url)


def remove_media_file(file_url: str | None, resource_type: str = "image") -> None:
    """Destroy an uploaded asset. Pass the resource type it was uploaded as:
    chat voice notes are "video" and documents are "raw"."""
    stored_key = object_storage.key_from_url(file_url)
    if stored_key is not None:
        directory, separator, _ = stored_key.rpartition("/")
        if separator:
            try:
                object_storage.delete_prefix(f"{directory}/")
            except Exception:
                logger.warning("Object storage delete failed for %s", stored_key, exc_info=True)
        return

    public_id = _cloudinary_public_id_from_url(file_url)
    if not public_id:
        return

    _require_cloudinary_configuration()

    timestamp = str(int(time.time()))
    destroy_payload = {
        "public_id": public_id,
        "timestamp": timestamp,
    }

    try:
        response = requests.post(
            _cloudinary_destroy_url().replace("/image/destroy", f"/{resource_type}/destroy"),
            data={
                **destroy_payload,
                "api_key": settings.cloudinary_api_key,
                "signature": _sign_cloudinary_payload(destroy_payload),
            },
            timeout=15,
        )
        response.raise_for_status()
    except requests.RequestException:
        # Never fail the caller over a leaked remote asset, but leave a trail.
        logger.warning("Cloudinary destroy failed for %s", public_id, exc_info=True)
        return


def build_video_upload_signature(
    folder: str = GUIDE_VIDEO_FOLDER, resource_type: str = "video"
) -> dict[str, str | int]:
    """Credentials for a browser to upload one video straight to Cloudinary.

    Tutorial videos are tens of megabytes. Streaming them through this API on
    the way to Cloudinary would hold a worker open for the whole transfer and
    buffer the file in memory, so the admin uploads directly and only tells us
    the resulting URL. The API secret stays here — what leaves is a signature
    over a fixed folder and a timestamp, which Cloudinary rejects once stale.
    """
    _require_cloudinary_configuration()

    target = _resolve_target(folder)
    timestamp = int(time.time())
    payload = {
        "timestamp": str(timestamp),
        "folder": target["asset_folder"],
    }

    return {
        "cloud_name": settings.cloudinary_cloud_name.strip(),
        "api_key": settings.cloudinary_api_key,
        "timestamp": timestamp,
        "folder": target["asset_folder"],
        "signature": _sign_cloudinary_payload(payload),
        "upload_url": (
            f"https://api.cloudinary.com/v1_1/"
            f"{settings.cloudinary_cloud_name.strip()}/{resource_type}/upload"
        ),
    }


def remove_video_file(file_url: str | None, public_id: str | None = None) -> None:
    """Destroy an uploaded video. Cloudinary files uploaded as `video` must be
    destroyed on the video endpoint — calling the image one reports success
    while leaving the asset (and its storage bill) in place."""
    if not settings.cloudinary_is_configured:
        return

    resolved_id = public_id or _cloudinary_public_id_from_url(file_url)
    if not resolved_id:
        return

    timestamp = str(int(time.time()))
    destroy_payload = {
        "public_id": resolved_id,
        "timestamp": timestamp,
    }

    try:
        response = requests.post(
            f"https://api.cloudinary.com/v1_1/"
            f"{settings.cloudinary_cloud_name.strip()}/video/destroy",
            data={
                **destroy_payload,
                "api_key": settings.cloudinary_api_key,
                "signature": _sign_cloudinary_payload(destroy_payload),
            },
            timeout=15,
        )
        response.raise_for_status()
    except requests.RequestException:
        # Losing the remote asset is a cleanup problem, never a reason to fail
        # the admin's delete — the row is what the app reads.
        return
