"""Take the hidden details off a photo without touching the picture.

A phone writes where a photo was taken into the file. The original is what we
serve publicly, so a seller photographing stock at home, or a shopper
photographing a parcel, would be publishing their address. The pixels, the
colour profile and which way up the photo goes are kept exactly as they were.
"""

from __future__ import annotations

import io
import re
import struct

from PIL import Image

_ORIENTATION = 0x0112
#: Everything an app may add to a photo is APP0 to APP15 or a comment. The picture needs
#: only JFIF (APP0), the colour profile (part of APP2) and Adobe's colour note (APP14).
#: The rest is where, when and with what it was taken, content credentials included.
_JPEG_EXTRAS = {*range(0xE0, 0xF0), 0xFE}
_JPEG_KEPT_EXTRAS = {0xE0: b"JFIF\x00", 0xE2: b"ICC_PROFILE\x00", 0xEE: b"Adobe"}
_JPEG_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
#: The parts a decoder must know start with a capital. These others change how it looks.
_PNG_KEPT_EXTRAS = {
    b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"iCCP", b"cICP", b"sBIT", b"pHYs", b"bKGD", b"acTL", b"fcTL", b"fdAT",
}
_WEBP_KEPT = {b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"}


def _orientation_segment(data: bytes) -> bytes:
    try:
        with Image.open(io.BytesIO(data)) as image:
            turned = image.getexif().get(_ORIENTATION, 1)
    except Exception:
        # Details too damaged to read are no reason to publish them.
        return b""
    if turned not in range(2, 9):
        return b""
    exif = Image.Exif()
    exif[_ORIENTATION] = turned
    body = exif.tobytes()
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def _clean_jpeg(data: bytes) -> bytes:
    kept = [data[:2], _orientation_segment(data)]
    index = 2
    while True:
        # Viewers skip stray and fill bytes before a marker, so they can't be a reason to give up.
        if (at := _JPEG_MARKER.search(data, index)) is None:
            raise ValueError("no JPEG marker left")
        index = at.start()
        marker = data[index + 1]
        if marker == 0xD9:
            kept.append(data[index : index + 2])
            return b"".join(kept)
        end = index + 2 + struct.unpack(">H", data[index + 2 : index + 4])[0]
        if marker == 0xDA:
            # Picture data runs to the next real marker.
            found = _JPEG_MARKER.search(data, end)
            if found is None:
                kept.append(data[index:])
                return b"".join(kept)
            end = found.start()
        kept_extra = _JPEG_KEPT_EXTRAS.get(marker)
        if marker not in _JPEG_EXTRAS or (kept_extra and data.startswith(kept_extra, index + 4)):
            kept.append(data[index:end])
        index = end


def _clean_png(data: bytes) -> bytes:
    kept = [data[:8]]
    index = 8
    while index < len(data):
        length, kind = struct.unpack(">I4s", data[index : index + 8])
        end = index + 12 + length
        if kind[:1].isupper() or kind in _PNG_KEPT_EXTRAS:
            kept.append(data[index:end])
        if kind == b"IEND":
            break
        index = end
    return b"".join(kept)


def _clean_webp(data: bytes) -> bytes:
    kept = []
    index = 12
    end_of_file = min(len(data), 8 + struct.unpack("<I", data[4:8])[0])
    while index < end_of_file:
        kind, length = struct.unpack("<4sI", data[index : index + 8])
        end = index + 8 + length + (length & 1)
        chunk = data[index:end]
        if kind == b"VP8X":
            # The flags that say an EXIF and an XMP part follow.
            chunk = chunk[:8] + bytes([chunk[8] & ~0x0C]) + chunk[9:]
        if kind in _WEBP_KEPT:
            kept.append(chunk)
        index = end
    body = b"WEBP" + b"".join(kept)
    return b"RIFF" + struct.pack("<I", len(body)) + body


_CLEANERS = {"image/jpeg": _clean_jpeg, "image/png": _clean_png, "image/webp": _clean_webp}


def without_hidden_details(content_type: str, data: bytes) -> bytes:
    """The same picture with no place, device or owner in it.

    A file too odd to take apart is returned as it came: whether it is a usable
    image is decided elsewhere.
    """
    try:
        return _CLEANERS[content_type](data)
    except (KeyError, IndexError, ValueError, OSError, SyntaxError, struct.error, Image.DecompressionBombError):
        return data
