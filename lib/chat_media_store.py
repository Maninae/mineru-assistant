"""Web chat media store: uploads from the phone and photos/videos from delivery scripts.

Public API (the web app and `scripts/deliver-output.py` import it; the daemon reads
the layout directly, see `lib/chat_media_sidecar.py`):
  - `ensure_media_dir(chat_dir)`, `read_sidecar(chat_dir, media_id)`, `content_path(chat_dir, sidecar)`
  - `sniff_upload(path, kind, duration_hint, name=None) -> SniffResult` (raises `MediaRejected`)
  - `finalize_upload(chat_dir, tmp_path, kind, name, duration_hint) -> sidecar` (origin upload, pending)
  - `mark_sent(chat_dir, media_id, client_msg_id) -> sidecar`
  - `store_outbound_media(chat_dir, src_path, caption) -> media event`
  - `sweep_media(chat_dir, now) -> counts` (retention, `lib/chat_media_sweep.py`)

Kinds (decided from bytes, never from a header or a name):
  - photo: JPEG kept; PNG/GIF/WebP/HEIC converted to JPEG by sips; final JPEG <= 20 MiB.
  - voice: ISO-BMFF with an audio track and no video track (brand fallback when the
    box tree cannot be walked); 0 < duration <= 185 s (box durations first, client hint last).
  - video: ISO-BMFF (not a HEIF major brand); brand `qt  ` -> .mov, else .mp4.
  - document: by the sanitized name's extension, with a content check.
Rejections carry a short machine reason; nothing here logs names, captions or bytes.

Python 3.9, stdlib only.
"""

import math
import os
import secrets
import shutil
import stat
import threading
from pathlib import Path
from typing import Dict, Optional

from lib import chat_event_log
from lib.chat_media_convert import ConversionFailed, convert_to_jpeg
from lib.chat_media_isobmff import IsoBmffMalformed, read_ftyp_brands, summarize_isobmff
from lib.chat_media_sidecar import (  # noqa: F401  (re-exported public API)
    MEDIA_FILE_MODE, SIDECAR_SUFFIX, content_path, ensure_media_dir, is_valid_media_id, media_dir_of, open_content, sidecar_path,
    new_sidecar_record, open_owned_regular_file, read_sidecar, temp_dir_of, write_sidecar,
)
from lib.chat_media_sniff import (
    DOCUMENT_MIME_BY_EXT, HEIF_BRANDS, QUICKTIME_BRAND, VOICE_FALLBACK_BRANDS, DocumentRejected, check_document,
    detect_image_format, image_dimensions, is_heif_brand_set, sanitize_document_name,
)
from lib.chat_media_sweep import sweep_media  # noqa: F401  (re-exported)

MIB = 1024 * 1024
UPLOAD_INPUT_CAPS = {"photo": 25 * MIB, "voice": 10 * MIB, "video": 100 * MIB, "document": 20 * MIB}
PHOTO_FINAL_MAX_BYTES = 20 * MIB
OUTBOUND_CAPS = {"photo": 25 * MIB, "video": 100 * MIB}
MAX_VOICE_SECONDS = 185.0
MAX_CAPTION_CHARS = 8000
COPY_CHUNK_BYTES = 64 * 1024
RASTER_MIME_EXT = {
    "jpeg": ("image/jpeg", ".jpg"),
    "png": ("image/png", ".png"),
    "gif": ("image/gif", ".gif"),
    "webp": ("image/webp", ".webp"),
}
MEDIA_EVENT_ORIGIN = "delivery"
SIDECAR_LOCK = threading.Lock()   # mark_sent read-modify-write


class MediaRejected(Exception):
    """An upload or outbound file failed its checks; `reason` is a short machine string."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SniffResult:
    """What the bytes are. `source_format` is the input's format (photos may still need conversion)."""

    __slots__ = ("kind", "mime", "ext", "source_format", "duration_s", "width", "height", "name")

    def __init__(self, kind: str, mime: str, ext: str, source_format: str, duration_s: Optional[float] = None,
                 width: Optional[int] = None, height: Optional[int] = None, name: Optional[str] = None) -> None:
        self.kind, self.mime, self.ext, self.source_format = kind, mime, ext, source_format
        self.duration_s, self.width, self.height, self.name = duration_s, width, height, name

    @property
    def needs_conversion(self) -> bool:
        return self.kind == "photo" and self.source_format != "jpeg"


def file_size_of(path: Path) -> int:
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise MediaRejected("not_regular")
    return info.st_size


def read_head(path: Path, count: int = 64) -> bytes:
    with open(path, "rb") as handle:
        return handle.read(count)


def summarize_or_none(path: Path, size: int):
    """The box summary, or None when the tree cannot be walked."""
    with open(path, "rb") as handle:
        try:
            return summarize_isobmff(handle, size)
        except IsoBmffMalformed:
            return None


def ftyp_brands(path: Path, size: int):
    with open(path, "rb") as handle:
        return read_ftyp_brands(handle, size)


def valid_duration_hint(duration_hint: Optional[float]) -> Optional[float]:
    if isinstance(duration_hint, (int, float)) and math.isfinite(duration_hint) and duration_hint > 0:
        return float(duration_hint)
    return None


def sniff_photo(path: Path, size: int) -> SniffResult:
    image_format = detect_image_format(read_head(path))
    if image_format is None:
        brands = ftyp_brands(path, size)
        if brands is None or not is_heif_brand_set(brands):
            raise MediaRejected("not_an_image")
        return SniffResult("photo", "image/jpeg", ".jpg", "heif")
    width, height = image_dimensions(path, image_format)
    return SniffResult("photo", "image/jpeg", ".jpg", image_format, width=width, height=height)


def sniff_voice(path: Path, size: int, duration_hint: Optional[float]) -> SniffResult:
    brands = ftyp_brands(path, size)
    if brands is None:
        raise MediaRejected("not_mp4_audio")
    summary = summarize_or_none(path, size)
    duration = None
    if summary is not None and summary.saw_moov and summary.tracks:
        handlers = summary.handler_types
        if b"vide" in handlers:
            raise MediaRejected("voice_has_video")
        if b"soun" not in handlers:
            raise MediaRejected("voice_no_audio")
        duration = summary.duration_seconds()
    elif not any(brand in VOICE_FALLBACK_BRANDS for brand in brands):
        raise MediaRejected("not_mp4_audio")
    if not duration:
        duration = valid_duration_hint(duration_hint)
    if duration is None or not math.isfinite(duration) or duration <= 0:
        raise MediaRejected("no_duration")
    if duration > MAX_VOICE_SECONDS:
        raise MediaRejected("voice_too_long")
    return SniffResult("voice", "audio/mp4", ".m4a", "isobmff", duration_s=round(duration, 3))


def sniff_video(path: Path, size: int) -> SniffResult:
    brands = ftyp_brands(path, size)
    if brands is None or brands[0] in HEIF_BRANDS:   # a HEIC/HEIF still is ISO-BMFF too, never a video
        raise MediaRejected("not_a_video")
    if brands[0] == QUICKTIME_BRAND:
        mime, ext = "video/quicktime", ".mov"
    else:
        mime, ext = "video/mp4", ".mp4"
    summary = summarize_or_none(path, size)
    width = height = duration = None
    if summary is not None:
        width, height = summary.video_dimensions()
        duration = summary.duration_seconds()
    return SniffResult("video", mime, ext, "isobmff", width=width, height=height,
                       duration_s=round(duration, 3) if duration else None)


def sniff_document(path: Path, name: Optional[str]) -> SniffResult:
    clean_name = sanitize_document_name(name)
    if clean_name is None:
        raise MediaRejected("bad_name")
    ext = clean_name[clean_name.rfind("."):]
    try:
        mime = check_document(path, ext)
    except DocumentRejected as rejected:
        raise MediaRejected(str(rejected))
    return SniffResult("document", mime, ext, "document", name=clean_name)


def sniff_upload(path: Path, kind: str, duration_hint: Optional[float], name: Optional[str] = None) -> SniffResult:
    """Decide what an uploaded file is from its bytes (see the module docstring)."""
    if kind not in UPLOAD_INPUT_CAPS:
        raise MediaRejected("bad_kind")
    size = file_size_of(Path(path))
    if size == 0:
        raise MediaRejected("empty")
    if size > UPLOAD_INPUT_CAPS[kind]:
        raise MediaRejected("too_large")
    if kind == "photo":
        result = sniff_photo(Path(path), size)
        if not result.needs_conversion and size > PHOTO_FINAL_MAX_BYTES:
            raise MediaRejected("too_large")
        return result
    if kind == "voice":
        return sniff_voice(Path(path), size, duration_hint)
    if kind == "video":
        return sniff_video(Path(path), size)
    return sniff_document(Path(path), name)


def remove_quietly(path: Path) -> None:
    try:
        os.unlink(str(path))
    except OSError:
        pass


def new_media_id(chat_dir: Path) -> str:
    """A fresh id with no file of that name yet."""
    for _ in range(8):
        media_id = secrets.token_hex(12)
        if not any(entry.name.startswith(media_id) for entry in os.scandir(media_dir_of(chat_dir))):
            return media_id
    raise OSError("no free media id")


def convert_photo(chat_dir: Path, tmp_path: Path) -> Path:
    """sips the upload to a JPEG inside `.tmp/`; returns the JPEG path (re-sniffed). Raises MediaRejected."""
    output_path = temp_dir_of(chat_dir) / ("%s.conv.jpg" % secrets.token_hex(8))
    try:
        convert_to_jpeg(Path(tmp_path), output_path)
        if os.path.islink(output_path) or detect_image_format(read_head(output_path)) != "jpeg":
            raise MediaRejected("convert_failed")
        if file_size_of(output_path) > PHOTO_FINAL_MAX_BYTES:
            raise MediaRejected("too_large")
    except ConversionFailed as failed:
        remove_quietly(output_path)
        raise MediaRejected(str(failed))
    except BaseException:
        remove_quietly(output_path)
        raise
    return output_path


def finalize_upload(chat_dir: Path, tmp_path: Path, kind: str, name: Optional[str],
                    duration_hint: Optional[float]) -> Dict:
    """Sniff (and convert) a fully received upload in `.tmp/`, move it in, write its pending sidecar.

    `tmp_path` must sit directly in `<chat_dir>/media/.tmp/`; it is consumed on success and
    removed on failure. Raises MediaRejected (or OSError for a filesystem fault).
    """
    tmp_path = Path(tmp_path)
    if tmp_path.parent != temp_dir_of(chat_dir):
        raise MediaRejected("bad_temp_path")
    content_source = tmp_path
    try:
        ensure_media_dir(chat_dir)
        result = sniff_upload(tmp_path, kind, duration_hint, name)
        width, height = result.width, result.height
        if result.needs_conversion:
            content_source = convert_photo(chat_dir, tmp_path)
            width, height = image_dimensions(content_source, "jpeg")
        size = file_size_of(content_source)
        os.chmod(str(content_source), MEDIA_FILE_MODE)
        media_id = new_media_id(chat_dir)
        record = new_sidecar_record(media_id, result.kind, result.mime, result.ext, size, "upload",
                                    duration_s=result.duration_s, width=width, height=height, name=result.name)
        os.replace(str(content_source), str(content_path(chat_dir, record)))
        try:
            write_sidecar(chat_dir, record)
        except BaseException:
            remove_quietly(content_path(chat_dir, record))
            raise
        return record
    finally:
        remove_quietly(tmp_path)
        if content_source != tmp_path:
            remove_quietly(content_source)


def mark_sent(chat_dir: Path, media_id: str, client_msg_id: str) -> Dict:
    """Atomically flip an upload's sidecar to `sent` for `client_msg_id`; returns it. Raises MediaRejected."""
    with SIDECAR_LOCK:
        record = read_sidecar(chat_dir, media_id)
        if record is None or record["origin"] != "upload":
            raise MediaRejected("unknown_media")
        if record["state"] == "sent" and record["client_msg_id"] != client_msg_id:
            raise MediaRejected("already_sent")
        record = dict(record, state="sent", client_msg_id=client_msg_id)
        return write_sidecar(chat_dir, record)


def copy_capped(source_fd: int, dest_path: Path, cap: int) -> int:
    """Copy at most `cap` bytes into a new private file; raises MediaRejected past the cap."""
    dest_fd = os.open(str(dest_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, MEDIA_FILE_MODE)
    copied = 0
    try:
        os.fchmod(dest_fd, MEDIA_FILE_MODE)
        while True:
            chunk = os.read(source_fd, COPY_CHUNK_BYTES)
            if not chunk:
                break
            copied += len(chunk)
            if copied > cap:
                raise MediaRejected("too_large")
            view = memoryview(chunk)
            while view:
                view = view[os.write(dest_fd, view):]
        os.fsync(dest_fd)
    finally:
        os.close(dest_fd)
    return copied


def sniff_outbound(path: Path, size: int) -> SniffResult:
    image_format = detect_image_format(read_head(path))
    if image_format is not None:
        if size > OUTBOUND_CAPS["photo"]:
            raise MediaRejected("too_large")
        mime, ext = RASTER_MIME_EXT[image_format]
        width, height = image_dimensions(path, image_format)
        return SniffResult("photo", mime, ext, image_format, width=width, height=height)
    result = sniff_video(path, size)
    if size > OUTBOUND_CAPS["video"]:
        raise MediaRejected("too_large")
    return result


def store_outbound_media(chat_dir: Path, src_path: Path, caption: Optional[str]) -> Dict:
    """Copy a script's photo/video into the store (origin outbound, sent) and append its `media` event."""
    chat_dir = Path(chat_dir)
    ensure_media_dir(chat_dir)
    try:
        source_fd, info = open_owned_or_readable(Path(src_path))
    except (OSError, PermissionError):
        raise MediaRejected("unreadable_source")
    staged = temp_dir_of(chat_dir) / ("%s.out.part" % secrets.token_hex(8))
    try:
        try:
            if info.st_size > max(OUTBOUND_CAPS.values()):
                raise MediaRejected("too_large")
            copy_capped(source_fd, staged, max(OUTBOUND_CAPS.values()))
        finally:
            os.close(source_fd)
        size = file_size_of(staged)
        if size == 0:
            raise MediaRejected("empty")
        result = sniff_outbound(staged, size)
        media_id = new_media_id(chat_dir)
        record = new_sidecar_record(media_id, result.kind, result.mime, result.ext, size, "outbound",
                                    duration_s=result.duration_s, width=result.width, height=result.height)
        os.replace(str(staged), str(content_path(chat_dir, record)))
        write_sidecar(chat_dir, record)
    finally:
        remove_quietly(staged)
    body = caption[:MAX_CAPTION_CHARS] if isinstance(caption, str) and caption.strip() else None
    meta = {key: record[key] for key in ("media_id", "kind", "mime", "size", "width", "height")}
    return chat_event_log.append_event(chat_dir, "media", MEDIA_EVENT_ORIGIN, body=body, meta=meta)


def open_owned_or_readable(path: Path):
    """A script's source file: a regular file (never a symlink); it may belong to any user we can read."""
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError("not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def free_bytes_on(path: Path) -> int:
    """Free space on the filesystem holding `path` (the upload route's 507 check)."""
    return shutil.disk_usage(str(path)).free
