"""Photos for the web chat media store: what the bytes are, how big they are, and the JPEG we keep.

Size gate (audit r1 S1): a photo's pixel dimensions are known and inside
`chat_media_probe.photo_dimensions_allowed` BEFORE sips decodes anything and before a
JPEG is kept; otherwise 400 `too_large` (unknown dimensions: `not_an_image`).
  - Dimensions are the larger of our own header parse (JPEG structure walk, PNG IHDR,
    GIF logical screen, WebP) and sips's header-only probe, side by side; HEIC has
    only the probe.
  - A JPEG must also pass the structure walk (`lib/chat_media_jpeg.py`), so `FF D8 FF`
    followed by HTML / SVG / PDF is `not_an_image`.
  - Anything whose long edge is over PHOTO_STORED_MAX_EDGE (4096) goes through sips
    with `-Z 4096`, JPEGs included; the sips output must itself be a structurally valid
    JPEG inside that edge.

Python 3.9, stdlib only.
"""

import os
import secrets
from pathlib import Path
from typing import Optional, Tuple

from lib.chat_media_convert import ConversionFailed, convert_to_jpeg
from lib.chat_media_isobmff import read_ftyp_brands
from lib.chat_media_jpeg import jpeg_structure_dimensions
from lib.chat_media_probe import PHOTO_STORED_MAX_EDGE, photo_dimensions_allowed, probe_pixel_dimensions
from lib.chat_media_sidecar import temp_dir_of
from lib.chat_media_sniff import detect_image_format, image_dimensions, is_heif_brand_set
from lib.chat_media_types import MediaRejected, SniffResult

PHOTO_FINAL_MAX_BYTES = 20 * 1024 * 1024
RASTER_MIME_EXT = {
    "jpeg": ("image/jpeg", ".jpg"),
    "png": ("image/png", ".png"),
    "gif": ("image/gif", ".gif"),
    "webp": ("image/webp", ".webp"),
}


def read_head(path: Path, count: int = 64) -> bytes:
    with open(path, "rb") as handle:
        return handle.read(count)


def remove_quietly(path: Path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        pass


def larger_known(first: Optional[int], second: Optional[int]) -> Optional[int]:
    known = [value for value in (first, second) if value]
    return max(known) if known else None


def measure_photo(path: Path, image_format: str) -> Tuple[int, int]:
    """(width, height) inside the size gate; raises MediaRejected (`not_an_image` / `too_large`)."""
    if image_format == "jpeg":
        own = jpeg_structure_dimensions(path)
        if own is None:
            raise MediaRejected("not_an_image")
        own_width, own_height = own
    elif image_format == "heif":
        own_width = own_height = None
    else:
        own_width, own_height = image_dimensions(path, image_format)
    probed_width, probed_height = probe_pixel_dimensions(path)
    width, height = larger_known(own_width, probed_width), larger_known(own_height, probed_height)
    if not width or not height:
        raise MediaRejected("not_an_image")
    if not photo_dimensions_allowed(width, height):
        raise MediaRejected("too_large")
    return width, height


def photo_format_of(path: Path, size: int) -> Optional[str]:
    """"jpeg" | "png" | "gif" | "webp" | "heif", or None."""
    image_format = detect_image_format(read_head(path))
    if image_format is not None:
        return image_format
    with open(path, "rb") as handle:
        brands = read_ftyp_brands(handle, size)
    return "heif" if brands is not None and is_heif_brand_set(brands) else None


def sniff_photo(path: Path, size: int) -> SniffResult:
    """An uploaded photo: always stored as JPEG (converted and/or resized by sips when needed)."""
    image_format = photo_format_of(path, size)
    if image_format is None:
        raise MediaRejected("not_an_image")
    width, height = measure_photo(path, image_format)
    return SniffResult("photo", "image/jpeg", ".jpg", image_format, width=width, height=height,
                       needs_resize=max(width, height) > PHOTO_STORED_MAX_EDGE)


def sniff_outbound_photo(path: Path, image_format: str) -> SniffResult:
    """A script's raster photo: kept in its own format unless it is over the stored edge (then JPEG)."""
    width, height = measure_photo(path, image_format)
    if max(width, height) > PHOTO_STORED_MAX_EDGE:
        return SniffResult("photo", "image/jpeg", ".jpg", image_format, width=width, height=height, needs_resize=True)
    mime, ext = RASTER_MIME_EXT[image_format]
    return SniffResult("photo", mime, ext, image_format, width=width, height=height)


def convert_photo(chat_dir: Path, source_path: Path, result: SniffResult) -> Tuple[Path, Tuple[int, int]]:
    """sips the photo to a JPEG inside `.tmp/`; returns (path, (width, height)). Raises MediaRejected."""
    output_path = temp_dir_of(chat_dir) / ("%s.conv.jpg" % secrets.token_hex(8))
    try:
        convert_to_jpeg(Path(source_path), output_path, PHOTO_STORED_MAX_EDGE if result.needs_resize else None)
        if os.path.islink(output_path):
            raise MediaRejected("convert_failed")
        dimensions = jpeg_structure_dimensions(output_path)
        if dimensions is None or max(dimensions) > PHOTO_STORED_MAX_EDGE:
            raise MediaRejected("convert_failed")
        if os.lstat(output_path).st_size > PHOTO_FINAL_MAX_BYTES:
            raise MediaRejected("too_large")
    except ConversionFailed as failed:
        remove_quietly(output_path)
        raise MediaRejected(str(failed))
    except BaseException:
        remove_quietly(output_path)
        raise
    return output_path, dimensions
