"""The one EXIF field a metadata strip must keep: orientation.

Phones store photos as the sensor saw them and leave turning to the viewer.
Dropping the whole EXIF block therefore turned portraits sideways (hunt
2026-12-31 #11). Pure functions over bytes: read the flag, or build a block
that carries nothing else. Any block that does not parse counts as "no turn".
"""

from __future__ import annotations

import struct

# JPEG puts this before the TIFF data; some WebP writers copy it.
EXIF_PREFIX = b"Exif\x00\x00"

_BYTE_ORDERS = {b"II": "<", b"MM": ">"}
_TIFF_MAGIC = 42
_ORIENTATION_TAG = 0x0112
_SHORT = 3
_TURNED = range(2, 9)  # 1 is upright: nothing to keep


def read_orientation(payload: bytes) -> int | None:
    """The orientation (2 to 8) an EXIF payload asks a viewer to apply, else None."""
    tiff = payload.removeprefix(EXIF_PREFIX)
    order = _BYTE_ORDERS.get(tiff[:2])
    if order is None:
        return None
    try:
        magic, ifd = struct.unpack_from(f"{order}HI", tiff, 2)
        if magic != _TIFF_MAGIC:
            return None
        (entries,) = struct.unpack_from(f"{order}H", tiff, ifd)
        for n in range(entries):
            tag, kind, count, value = struct.unpack_from(f"{order}HHIH", tiff, ifd + 2 + 12 * n)
            if tag == _ORIENTATION_TAG:
                return value if kind == _SHORT and count == 1 and value in _TURNED else None
    except struct.error:
        return None
    return None


def minimal_exif(orientation: int) -> bytes:
    """TIFF data holding the orientation and nothing else (no JPEG prefix)."""
    entry = struct.pack(">HHIHH", _ORIENTATION_TAG, _SHORT, 1, orientation, 0)
    return b"MM" + struct.pack(">HIH", _TIFF_MAGIC, 8, 1) + entry + struct.pack(">I", 0)


__all__ = ["EXIF_PREFIX", "read_orientation", "minimal_exif"]
