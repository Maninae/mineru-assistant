"""Web chat media store: uploads from the phone and photos/videos from delivery scripts.

Public API (the web app and `lib/outbound` import it; the daemon reads
the layout directly, see `lib/chat_media_sidecar.py`):
  - `ensure_media_dir(chat_dir)`, `read_sidecar(chat_dir, media_id)`, `content_path(chat_dir, sidecar)`
  - `sniff_upload(path, kind, duration_hint, name=None) -> SniffResult` (raises `MediaRejected`)
  - `finalize_upload(chat_dir, tmp_path, kind, name, duration_hint) -> sidecar` (origin upload, pending)
  - `mark_sent(chat_dir, media_id, client_msg_id) -> sidecar`
  - `store_outbound_media(chat_dir, src_path, caption, extra_meta=None) -> media event`
  - `sweep_media(chat_dir, now) -> counts` (retention, `lib/chat_media_sweep.py`)

Kinds (decided from bytes, never from a header or a name):
  - photo (`lib/chat_media_photo.py`): pixel dimensions gated before any decode; a
    structurally valid JPEG up to 4096 px is kept, anything else (PNG/GIF/WebP/HEIC, or
    a larger JPEG) becomes a JPEG of at most 4096 px via sips; final JPEG <= 20 MiB.
  - voice (`lib/chat_media_voice.py`, which owns the length rule): ISO-BMFF whose box
    tree walks to an AAC or Opus audio track and no video track; `int(duration) <= 180`.
  - video: ISO-BMFF (not a HEIF major brand); brand `qt  ` -> .mov, else .mp4.
  - document: by the sanitized name's extension, with a content check.
Rejections carry a short machine reason; nothing here logs names, captions or bytes.
Content is fsynced (file and directory) before its sidecar is written.

Python 3.9, stdlib only.
"""

import os
import secrets
import shutil
import stat
from pathlib import Path
from typing import Dict, Optional

from lib import chat_event_log
from lib.chat_media_isobmff import IsoBmffMalformed, read_ftyp_brands, summarize_isobmff
from lib.chat_media_photo import (  # noqa: F401  (PHOTO_FINAL_MAX_BYTES, read_head re-exported)
    PHOTO_FINAL_MAX_BYTES, convert_photo, read_head, remove_quietly, sniff_outbound_photo, sniff_photo,
)
from lib.chat_media_sidecar import (  # noqa: F401  (re-exported public API)
    MEDIA_FILE_MODE, SIDECAR_LOCK, SIDECAR_SUFFIX, content_path, ensure_media_dir, fsync_path, is_valid_media_id,
    media_dir_of, open_content, sidecar_path, new_sidecar_record, open_owned_regular_file, read_sidecar,
    temp_dir_of, write_sidecar,
)
from lib.chat_media_sniff import (  # noqa: F401  (sanitize_document_name re-exported)
    DOCUMENT_MIME_BY_EXT, HEIF_BRANDS, QUICKTIME_BRAND, DocumentRejected, check_document, detect_image_format,
    sanitize_document_name,
)
from lib.chat_media_sweep import PENDING_BUDGET_BYTES, STORE_HARD_CEILING_BYTES, pending_upload_bytes, sweep_media  # noqa: F401  (re-exported)
from lib.chat_media_admission import admit_upload  # noqa: F401,E402  (re-exported)
from lib.chat_media_types import MediaRejected, SniffResult  # noqa: F401  (re-exported)
from lib.chat_media_voice import VOICE_MAX_DURATION_SECONDS, sniff_voice  # noqa: F401  (re-exported)

MIB = 1024 * 1024
UPLOAD_INPUT_CAPS = {"photo": 25 * MIB, "voice": 10 * MIB, "video": 100 * MIB, "document": 20 * MIB}
OUTBOUND_CAPS = {"photo": 25 * MIB, "video": 100 * MIB}
MAX_CAPTION_CHARS = 8000
COPY_CHUNK_BYTES = 64 * 1024
MEDIA_EVENT_ORIGIN = "delivery"


def file_size_of(path: Path) -> int:
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        raise MediaRejected("not_regular")
    return info.st_size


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


def new_media_id(chat_dir: Path) -> str:
    """A fresh id with no file of that name yet."""
    for _ in range(8):
        media_id = secrets.token_hex(12)
        if not any(entry.name.startswith(media_id) for entry in os.scandir(media_dir_of(chat_dir))):
            return media_id
    raise OSError("no free media id")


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
            content_source, (width, height) = convert_photo(chat_dir, tmp_path, result)
        size = file_size_of(content_source)
        os.chmod(str(content_source), MEDIA_FILE_MODE)
        media_id = new_media_id(chat_dir)
        record = new_sidecar_record(media_id, result.kind, result.mime, result.ext, size, "upload",
                                    duration_s=result.duration_s, width=width, height=height, name=result.name)
        fsync_path(content_source)
        os.replace(str(content_source), str(content_path(chat_dir, record)))
        try:
            fsync_path(media_dir_of(chat_dir))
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
        return sniff_outbound_photo(path, image_format)
    result = sniff_video(path, size)
    if size > OUTBOUND_CAPS["video"]:
        raise MediaRejected("too_large")
    return result


def store_outbound_media(chat_dir: Path, src_path: Path, caption: Optional[str],
                         extra_meta: Optional[Dict] = None) -> Dict:
    """Copy a script's photo/video into the store (origin outbound, sent) and append its `media` event.

    `extra_meta` joins the event's meta (the sender's keys, `lib/outbound/webchat_surface.py`); the
    media fields win on a clash.
    """
    chat_dir = Path(chat_dir)
    ensure_media_dir(chat_dir)
    try:
        source_fd, info = open_owned_or_readable(Path(src_path))
    except (OSError, PermissionError):
        raise MediaRejected("unreadable_source")
    staged = temp_dir_of(chat_dir) / ("%s.out.part" % secrets.token_hex(8))
    content_source = None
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
        content_source, width, height = staged, result.width, result.height
        if result.needs_resize:   # an outbound photo keeps its format unless it is over the stored edge
            content_source, (width, height) = convert_photo(chat_dir, staged, result)
            os.chmod(str(content_source), MEDIA_FILE_MODE)
            fsync_path(content_source)
            size = file_size_of(content_source)
        media_id = new_media_id(chat_dir)
        record = new_sidecar_record(media_id, result.kind, result.mime, result.ext, size, "outbound",
                                    duration_s=result.duration_s, width=width, height=height)
        os.replace(str(content_source), str(content_path(chat_dir, record)))
        fsync_path(media_dir_of(chat_dir))
        write_sidecar(chat_dir, record)
    finally:
        remove_quietly(staged)
        if content_source is not None and content_source != staged:
            remove_quietly(content_source)
    body = caption[:MAX_CAPTION_CHARS] if isinstance(caption, str) and caption.strip() else None
    meta = dict(extra_meta or {})
    meta.update({key: record[key] for key in ("media_id", "kind", "mime", "size", "width", "height")})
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
