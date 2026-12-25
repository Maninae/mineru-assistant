"""Structural check of an untrusted JPEG: the one place a JPEG's size is read.

`jpeg_structure_dimensions(path)` returns (width, height) only for a file that is shaped
like a JPEG: SOI, then well-formed marker segments, a SOF with non-zero dimensions, and
then scan data (SOS) or EOI, all inside the first JPEG_SCAN_MAX_BYTES. Anything else
(`FF D8 FF` + HTML / SVG / PDF, a SOF-less stream, a truncated segment) is None.

- The scan window is read into memory once and walked by index; runs of 0xFF fill
  bytes are skipped with one regex match (C speed), so a 4 MiB run of 0xFF costs
  milliseconds, not one seek per byte.
- Extraneous bytes between segments are skipped to the next 0xFF (`bytes.find`), as
  libjpeg does ("Corrupt JPEG data: N extraneous bytes before marker"), so a sloppy
  but decodable file still passes; what must be there is SOF and then SOS or EOI.
- At most MAX_SEGMENTS markers before the scan, counting every marker the loop meets
  (standalone RST/TEM markers and junk-skipped ones included; real files carry a few
  dozen), so no byte pattern makes the walk cost more than 1024 steps (audit r2 n2:
  2M x `FF D0` used to take 0.59 s).

Python 3.9, stdlib only.
"""

import re
import struct
from pathlib import Path
from typing import Optional, Tuple

# A JPEG header never needs more than this before the scan (EXIF/ICC/MPF segments come first).
JPEG_SCAN_MAX_BYTES = 4 * 1024 * 1024
MAX_SEGMENTS = 1024
JPEG_SOF_MARKERS = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}
MARKER_SOS = 0xDA
MARKER_EOI = 0xD9
FILL_BYTES = re.compile(b"\xff+")


def is_standalone_marker(code: int) -> bool:
    """TEM and RST0-7 carry no length field."""
    return code == 0x01 or 0xD0 <= code <= 0xD7


def walk_jpeg_segments(data: bytes) -> Optional[Tuple[int, int]]:
    """(width, height) from a well-formed segment run in `data`, else None (rules in the module docstring)."""
    if data[:2] != b"\xff\xd8":
        return None
    position, segments, dimensions = 2, 0, None
    while position < len(data):
        segments += 1
        if segments > MAX_SEGMENTS:
            return None
        if data[position] != 0xFF:
            position = data.find(b"\xff", position)
            if position < 0:
                return None
        position = FILL_BYTES.match(data, position).end()
        if position >= len(data):
            return None
        code = data[position]
        position += 1
        if code in (MARKER_SOS, MARKER_EOI):
            return dimensions
        if is_standalone_marker(code):
            continue
        if code == 0x00 or position + 2 > len(data):
            return None
        length = struct.unpack(">H", data[position:position + 2])[0]
        if length < 2:
            return None
        if code in JPEG_SOF_MARKERS and dimensions is None:
            body = data[position + 2:position + 7]
            if len(body) < 5:
                return None
            height, width = struct.unpack(">HH", body[1:5])
            if not width or not height:
                return None
            dimensions = (width, height)
        position += length
    return None


def jpeg_structure_dimensions(path: Path) -> Optional[Tuple[int, int]]:
    """(width, height) of a structurally valid JPEG at `path`, else None."""
    with open(path, "rb") as handle:
        return walk_jpeg_segments(handle.read(JPEG_SCAN_MAX_BYTES))
