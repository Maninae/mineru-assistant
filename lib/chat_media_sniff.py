"""Content sniffing for web chat media: formats are decided from bytes, never from headers or names.

- `detect_image_format(head)`: "jpeg" | "png" | "gif" | "webp" | None from the magic bytes.
- `image_dimensions(path, image_format)`: (width, height) from the header structures
  (JPEG SOF scan, PNG IHDR, GIF screen descriptor, WebP VP8/VP8L/VP8X), or (None, None).
- `is_heif_brand_set(brands)`: HEIC/HEIF by `ftyp` major or compatible brand.
- `check_document(path, ext)`: PDF magic, or whole-file UTF-8 with no NUL for text types.
- `sanitize_document_name(raw)`: the one place an untrusted file name is cleaned.

Python 3.9, stdlib only.
"""

import codecs
import re
import struct
import unicodedata
from pathlib import Path
from typing import Iterable, Optional, Tuple

HEIF_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"})
VOICE_FALLBACK_BRANDS = frozenset({b"M4A ", b"mp42", b"isom", b"iso2", b"iso5", b"iso6", b"mp41", b"dash"})
QUICKTIME_BRAND = b"qt  "

DOCUMENT_MIME_BY_EXT = {
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/plain",
    ".csv": "text/plain",
    ".json": "application/json",
    ".log": "text/plain",
    ".tsv": "text/plain",
    ".yaml": "application/x-yaml",
    ".yml": "application/x-yaml",
}
PDF_MAGIC = b"%PDF-"
MAX_DOCUMENT_NAME_CHARS = 120
DOCUMENT_NAME_DISALLOWED = re.compile(r"[^A-Za-z0-9 ._()\-]")
RUN_OF_SPACES = re.compile(r" {2,}")
READ_CHUNK_BYTES = 64 * 1024
# A JPEG header scan never needs more than this before the SOF marker (EXIF/ICC segments come first).
JPEG_SCAN_MAX_BYTES = 4 * 1024 * 1024
JPEG_SOF_MARKERS = frozenset(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}


class DocumentRejected(Exception):
    """A document failed its content check; the message is a short machine reason."""


def detect_image_format(head: bytes) -> Optional[str]:
    """Raster format from the first bytes, or None."""
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def is_heif_brand_set(brands: Iterable[bytes]) -> bool:
    return any(brand in HEIF_BRANDS for brand in brands)


def jpeg_dimensions(handle) -> Tuple[Optional[int], Optional[int]]:
    """Walk JPEG segments to the first SOF; bounded by JPEG_SCAN_MAX_BYTES."""
    handle.seek(2)
    scanned = 2
    while scanned < JPEG_SCAN_MAX_BYTES:
        marker = handle.read(2)
        if len(marker) < 2 or marker[0] != 0xFF:
            return None, None
        code = marker[1]
        scanned += 2
        if code == 0xFF:          # fill byte: step back one and retry
            handle.seek(-1, 1)
            scanned -= 1
            continue
        if code in (0x01,) or 0xD0 <= code <= 0xD7:
            continue              # standalone markers carry no length
        length_bytes = handle.read(2)
        if len(length_bytes) < 2:
            return None, None
        length = struct.unpack(">H", length_bytes)[0]
        if length < 2:
            return None, None
        if code in JPEG_SOF_MARKERS:
            body = handle.read(5)
            if len(body) < 5:
                return None, None
            height, width = struct.unpack(">HH", body[1:5])
            return (width or None), (height or None)
        handle.seek(length - 2, 1)
        scanned += length
    return None, None


def image_dimensions(path: Path, image_format: str) -> Tuple[Optional[int], Optional[int]]:
    """(width, height) from the format's header, or (None, None) when it cannot be read."""
    with open(path, "rb") as handle:
        if image_format == "jpeg":
            return jpeg_dimensions(handle)
        head = handle.read(32)
    if image_format == "png" and len(head) >= 24 and head[12:16] == b"IHDR":
        width, height = struct.unpack(">II", head[16:24])
        return (width or None), (height or None)
    if image_format == "gif" and len(head) >= 10:
        width, height = struct.unpack("<HH", head[6:10])
        return (width or None), (height or None)
    if image_format == "webp" and len(head) >= 30:
        chunk = head[12:16]
        if chunk == b"VP8 " and head[23:26] == b"\x9d\x01\x2a":
            width, height = struct.unpack("<HH", head[26:30])
            return (width & 0x3FFF) or None, (height & 0x3FFF) or None
        if chunk == b"VP8L" and head[20] == 0x2F:
            bits = int.from_bytes(head[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        if chunk == b"VP8X":
            width = int.from_bytes(head[24:27], "little") + 1
            height = int.from_bytes(head[27:30], "little") + 1
            return width, height
    return None, None


def check_document(path: Path, ext: str) -> str:
    """The stored mime for a document whose content passes its check; raises DocumentRejected."""
    mime = DOCUMENT_MIME_BY_EXT.get(ext)
    if mime is None:
        raise DocumentRejected("document_type")
    with open(path, "rb") as handle:
        if ext == ".pdf":
            if handle.read(len(PDF_MAGIC)) != PDF_MAGIC:
                raise DocumentRejected("not_pdf")
            return mime
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        while True:
            chunk = handle.read(READ_CHUNK_BYTES)
            if b"\x00" in chunk:
                raise DocumentRejected("nul_byte")
            try:
                decoder.decode(chunk, final=not chunk)
            except UnicodeDecodeError:
                raise DocumentRejected("not_utf8")
            if not chunk:
                return mime


def sanitize_document_name(raw_name: object) -> Optional[str]:
    """The cleaned name (ends in an allowed extension), or None when nothing usable is left.

    NFC, only `[A-Za-z0-9 ._()-]` kept, space runs collapsed, leading dots and outer
    spaces stripped. Longer than 120 characters: the stem is cut so the extension survives.
    """
    if not isinstance(raw_name, str):
        return None
    name = unicodedata.normalize("NFC", raw_name)
    name = DOCUMENT_NAME_DISALLOWED.sub("", name)
    name = RUN_OF_SPACES.sub(" ", name).strip().lstrip(".").strip()
    dot = name.rfind(".")
    if dot <= 0:
        return None
    stem, ext = name[:dot].rstrip(" ."), name[dot:].lower()
    if ext not in DOCUMENT_MIME_BY_EXT or not stem:
        return None
    stem = stem[: MAX_DOCUMENT_NAME_CHARS - len(ext)].rstrip(" .")
    if not stem:
        return None
    return stem + ext
