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
#: Exif and XMP (APP1), Photoshop/IPTC (APP13) and comments.
_JPEG_PRIVATE = {0xE1, 0xED, 0xFE}
_JPEG_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
_PNG_PRIVATE = {b"eXIf", b"tEXt", b"iTXt", b"zTXt", b"tIME"}
_WEBP_PRIVATE = {b"EXIF", b"XMP "}


def _orientation_segment(data: bytes) -> bytes:
    with Image.open(io.BytesIO(data)) as image:
        turned = image.getexif().get(_ORIENTATION, 1)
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
        # Any number of fill bytes may stand before a marker.
        while data[index + 1] == 0xFF:
            index += 1
        if data[index] != 0xFF:
            raise ValueError("not a JPEG marker")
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
        # APP2 "MPF" points at extra pictures after the end, which carry details of their own.
        if marker not in _JPEG_PRIVATE and not (marker == 0xE2 and data[index + 4 : index + 8] == b"MPF\x00"):
            kept.append(data[index:end])
        index = end


def _clean_png(data: bytes) -> bytes:
    kept = [data[:8]]
    index = 8
    while index < len(data):
        length, kind = struct.unpack(">I4s", data[index : index + 8])
        end = index + 12 + length
        if kind not in _PNG_PRIVATE:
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
        if kind not in _WEBP_PRIVATE:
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
