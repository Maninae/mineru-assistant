"""Web chat media layout and sidecars: the on-disk contract shared by the web app, scripts and the daemon.

Layout under `<chat_dir>/media/` (0700, `.tmp/` beside the items, also 0700):
  - `<media_id><ext>`: the content (0600).
  - `<media_id>.meta.json`: the sidecar (0600), written LAST, so a sidecar means
    the content is complete. (`.meta.json`, not `.json`: a JSON document's content
    file is `<media_id>.json`.)
  - `media_id` is 24 lowercase hex characters (always `fullmatch`ed).

Every read here refuses symlinks, non-regular files and files another user owns,
and `read_sidecar` validates every field before anything trusts it.

Python 3.9, stdlib only.
"""

import json
import math
import os
import re
import stat
import threading
import time
from pathlib import Path
from typing import Dict, Optional, Tuple

from lib.chat_event_log import ensure_chat_dir
from lib.chat_media_sniff import DOCUMENT_MIME_BY_EXT, sanitize_document_name

MEDIA_DIRNAME = "media"
TEMP_DIRNAME = ".tmp"
SIDECAR_SUFFIX = ".meta.json"
SIDECAR_VERSION = 1
MEDIA_DIR_MODE = 0o700
MEDIA_FILE_MODE = 0o600
MAX_SIDECAR_BYTES = 8 * 1024
MEDIA_ID_PATTERN = re.compile(r"[0-9a-f]{24}")
# Every read-modify-write of a sidecar (mark_sent, and the sweep's re-check before it removes an item).
SIDECAR_LOCK = threading.Lock()
CLIENT_MSG_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{8,64}")

KINDS = ("photo", "voice", "video", "document")
# upload: the web composer; outbound: a delivery script; mirror: a Telegram photo the daemon copied in.
ORIGINS = ("upload", "outbound", "mirror")
STATES = ("pending", "sent")

UPLOAD_MIME_EXT = {
    "photo": {("image/jpeg", ".jpg")},
    "voice": {("audio/mp4", ".m4a")},
    "video": {("video/mp4", ".mp4"), ("video/quicktime", ".mov")},
    "document": {(mime, ext) for ext, mime in DOCUMENT_MIME_BY_EXT.items()},
}
# Script-written media keeps its own raster format (never converted).
OUTBOUND_MIME_EXT = {
    "photo": {("image/jpeg", ".jpg"), ("image/png", ".png"), ("image/gif", ".gif"), ("image/webp", ".webp")},
    "video": {("video/mp4", ".mp4"), ("video/quicktime", ".mov")},
}
# Telegram photos mirrored by the daemon: always a checked JPEG it already fetched.
MIRROR_MIME_EXT = {
    "photo": {("image/jpeg", ".jpg")},
}
MIME_EXT_BY_ORIGIN = {"upload": UPLOAD_MIME_EXT, "outbound": OUTBOUND_MIME_EXT, "mirror": MIRROR_MIME_EXT}
SIDECAR_KEYS = frozenset({"v", "media_id", "kind", "mime", "ext", "size", "created", "origin", "state",
                          "client_msg_id", "duration_s", "width", "height", "name"})


def is_valid_media_id(candidate: object) -> bool:
    return isinstance(candidate, str) and MEDIA_ID_PATTERN.fullmatch(candidate) is not None


def ensure_private_dir(path: Path) -> Path:
    """Create `path` 0700 if missing; refuse a symlink, a non-directory, a foreign owner or a loose mode."""
    if not path.exists() and not path.is_symlink():
        try:
            os.mkdir(path, MEDIA_DIR_MODE)
            os.chmod(path, MEDIA_DIR_MODE)
        except FileExistsError:
            pass
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PermissionError("media dir is not a real directory")
    if info.st_uid != os.getuid():
        raise PermissionError("media dir is owned by another user")
    if info.st_mode & 0o077:
        raise PermissionError("media dir grants group/other access")
    return path


def ensure_media_dir(chat_dir: Path) -> Path:
    """`<chat_dir>/media/` (and its `.tmp/`), created private and checked; returns the media dir."""
    media_dir = ensure_private_dir(ensure_chat_dir(Path(chat_dir)) / MEDIA_DIRNAME)
    ensure_private_dir(media_dir / TEMP_DIRNAME)
    return media_dir


def media_dir_of(chat_dir: Path) -> Path:
    return Path(chat_dir) / MEDIA_DIRNAME


def temp_dir_of(chat_dir: Path) -> Path:
    return media_dir_of(chat_dir) / TEMP_DIRNAME


def sidecar_path(chat_dir: Path, media_id: str) -> Path:
    return media_dir_of(chat_dir) / (media_id + SIDECAR_SUFFIX)


def content_path(chat_dir: Path, sidecar: Dict) -> Path:
    """Where a validated sidecar's content lives."""
    return media_dir_of(chat_dir) / (sidecar["media_id"] + sidecar["ext"])


def open_owned_regular_file(path: Path) -> Tuple[int, os.stat_result]:
    """Read-only fd (O_NOFOLLOW) for a regular file this user owns; raises OSError/PermissionError."""
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError("not a regular file")
        if info.st_uid != os.getuid():
            raise PermissionError("owned by another user")
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def open_content(chat_dir: Path, sidecar: Dict) -> Tuple[int, int]:
    """(fd, size) of a sidecar's content; its size must equal the sidecar's. Raises OSError/PermissionError."""
    fd, info = open_owned_regular_file(content_path(chat_dir, sidecar))
    if info.st_size != sidecar["size"]:
        os.close(fd)
        raise PermissionError("content size differs from its sidecar")
    return fd, info.st_size


def is_optional_positive_int(value: object) -> bool:
    return value is None or (type(value) is int and 0 < value < 2 ** 31)


def validate_sidecar(record: object, expected_media_id: str) -> Optional[Dict]:
    """The record when every field holds a value the contract allows, else None."""
    if not isinstance(record, dict) or set(record) != SIDECAR_KEYS:
        return None
    if record["v"] != SIDECAR_VERSION or record["media_id"] != expected_media_id:
        return None
    kind, origin, state = record["kind"], record["origin"], record["state"]
    if kind not in KINDS or origin not in ORIGINS or state not in STATES:
        return None
    allowed_pairs = MIME_EXT_BY_ORIGIN[origin].get(kind, set())
    if (record["mime"], record["ext"]) not in allowed_pairs:
        return None
    if type(record["size"]) is not int or record["size"] < 0:
        return None
    created = record["created"]
    if type(created) not in (int, float) or not math.isfinite(created) or created < 0:
        return None
    client_msg_id = record["client_msg_id"]
    if client_msg_id is not None and (not isinstance(client_msg_id, str)
                                      or CLIENT_MSG_ID_PATTERN.fullmatch(client_msg_id) is None):
        return None
    if origin in ("outbound", "mirror") and state != "sent":
        return None
    if origin == "mirror" and (client_msg_id is not None or record["width"] is None or record["height"] is None):
        return None
    duration = record["duration_s"]
    if duration is not None and (type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0):
        return None
    if not is_optional_positive_int(record["width"]) or not is_optional_positive_int(record["height"]):
        return None
    name = record["name"]
    if kind == "document":
        if not isinstance(name, str) or sanitize_document_name(name) != name or not name.endswith(record["ext"]):
            return None
    elif name is not None:
        return None
    return record


def read_sidecar(chat_dir: Path, media_id: object) -> Optional[Dict]:
    """The validated sidecar for `media_id`, or None (bad id, missing, symlink, foreign, oversize, invalid)."""
    if not is_valid_media_id(media_id):
        return None
    try:
        fd, info = open_owned_regular_file(sidecar_path(chat_dir, media_id))
    except (OSError, PermissionError):
        return None
    try:
        if info.st_size > MAX_SIDECAR_BYTES:
            return None
        raw = os.read(fd, MAX_SIDECAR_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return validate_sidecar(record, media_id)


def write_private_file_atomically(temp_path: Path, final_path: Path, data: bytes) -> None:
    """0600 temp (O_EXCL|O_NOFOLLOW), fsync, `os.replace` to `final_path`; the temp never survives."""
    fd = os.open(str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, MEDIA_FILE_MODE)
    try:
        try:
            os.fchmod(fd, MEDIA_FILE_MODE)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(temp_path), str(final_path))
    except BaseException:
        try:
            os.unlink(str(temp_path))
        except OSError:
            pass
        raise


def fsync_path(path: Path) -> None:
    """fsync a file or directory we own (O_NOFOLLOW), so it is durable before a sidecar names it."""
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_sidecar(chat_dir: Path, record: Dict) -> Dict:
    """Validate and atomically (re)write a sidecar; returns the record. Raises ValueError when invalid."""
    if validate_sidecar(record, record.get("media_id")) is None:
        raise ValueError("sidecar record is not valid")
    encoded = json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    temp_path = temp_dir_of(chat_dir) / ("%s.%d.%s.side" % (record["media_id"], os.getpid(), os.urandom(4).hex()))
    write_private_file_atomically(temp_path, sidecar_path(chat_dir, record["media_id"]), encoded)
    return record


def new_sidecar_record(media_id: str, kind: str, mime: str, ext: str, size: int, origin: str,
                       duration_s: Optional[float] = None, width: Optional[int] = None,
                       height: Optional[int] = None, name: Optional[str] = None) -> Dict:
    return {
        "v": SIDECAR_VERSION, "media_id": media_id, "kind": kind, "mime": mime, "ext": ext, "size": size,
        "created": round(time.time(), 3), "origin": origin, "state": "pending" if origin == "upload" else "sent",
        "client_msg_id": None, "duration_s": duration_s, "width": width, "height": height, "name": name,
    }
