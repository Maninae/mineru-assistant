"""Imported chat history: old Telegram transcripts the web chat can scroll back into.

Store: `<chat_dir>/history/imported.jsonl` (dir 0700, file 0600, both ours, no symlinks).
One JSON object per line, sorted by `(ts, hid)`:
    {"v": 1, "hid": <24 hex>, "ts": float, "role": "owner"|"assistant", "body": str,
     "excerpt": bool, "media_kind": null|"photo"|"voice"|"document"|"video",
     "source_date": "YYYY-MM-DD"}

- Written ONLY by the import CLI (`scripts/chat_history_import/`): a whole-file rewrite
  into `history/.imported.jsonl.tmp`, fsync, `os.replace`, under `flock` on
  `history/history.lock` (`history_write_lock`). The web app never writes here.
- Read by the web app without locking (the replace is atomic), through
  `ImportedHistoryCache`, keyed by (inode, size, mtime_ns).
- Caps: MAX_IMPORTED_ENTRIES (200000) entries, MAX_IMPORTED_FILE_BYTES (64 MiB),
  body <= MAX_BODY_BYTES (64 KiB of UTF-8). The writer refuses past a cap (ValueError);
  the reader drops invalid lines and stops at the entry cap.
- Bodies are untrusted text (transcripts of outside conversations): never HTML on the
  server, never logged. Nothing here logs.
- A reader that meets an unsafe path (symlink, foreign owner, loose dir mode, oversize
  file) sees an empty store: fail closed, show nothing.

Python 3.9, stdlib only.
"""

import bisect
import contextlib
import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import stat
import threading
import time
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple

from lib.chat_event_log import ensure_chat_dir

HISTORY_DIRNAME = "history"
IMPORTED_FILENAME = "imported.jsonl"
IMPORTED_TEMP_FILENAME = ".imported.jsonl.tmp"
HISTORY_LOCK_FILENAME = "history.lock"
REMOVED_FILENAME_FORMAT = "removed-%s.jsonl"
HISTORY_DIR_MODE = 0o700
HISTORY_FILE_MODE = 0o600

ENTRY_VERSION = 1
MAX_IMPORTED_ENTRIES = 200000
MAX_IMPORTED_FILE_BYTES = 64 * 1024 * 1024
MAX_BODY_BYTES = 64 * 1024
LOCK_WAIT_SECONDS = 10.0
LOCK_RETRY_SECONDS = 0.05

ROLES = ("owner", "assistant")
MEDIA_KINDS = (None, "photo", "voice", "document", "video")
ENTRY_KEYS = frozenset({"v", "hid", "ts", "role", "body", "excerpt", "media_kind", "source_date"})
HID_PATTERN = re.compile(r"[0-9a-f]{24}")
SOURCE_DATE_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
HID_HEX_CHARS = 24

# A row is a compact tuple (the cache can hold up to 200000): field order below.
ROW_FIELDS = ("ts", "hid", "role", "body", "excerpt", "media_kind", "source_date")


class HistoryLockTimeout(Exception):
    """Another import holds `history.lock` past LOCK_WAIT_SECONDS."""


def history_dir_of(chat_dir: Path) -> Path:
    return Path(chat_dir) / HISTORY_DIRNAME


def imported_path(chat_dir: Path) -> Path:
    return history_dir_of(chat_dir) / IMPORTED_FILENAME


def make_hid(source_date: str, hhmm: str, index_in_minute: int, role: str, body: str) -> str:
    """First 24 hex of sha256(`source_date|HH:MM|index|role|body`): same input, same id."""
    material = "%s|%s|%d|%s|%s" % (source_date, hhmm, index_in_minute, role, body)
    return hashlib.sha256(material.encode("utf-8", "surrogatepass")).hexdigest()[:HID_HEX_CHARS]


def is_valid_source_date(value: object) -> bool:
    if not isinstance(value, str) or SOURCE_DATE_PATTERN.fullmatch(value) is None:
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def body_fits(body: str) -> bool:
    """UTF-8-encodable (no lone surrogates) and at most MAX_BODY_BYTES."""
    if len(body) > MAX_BODY_BYTES:
        return False
    try:
        return len(body.encode("utf-8")) <= MAX_BODY_BYTES
    except UnicodeEncodeError:
        return False


def validate_entry(record: object) -> Optional[Dict]:
    """The record when every field holds an allowed value, else None."""
    if not isinstance(record, dict) or set(record) != ENTRY_KEYS:
        return None
    if type(record["v"]) is not int or record["v"] != ENTRY_VERSION:
        return None
    if not isinstance(record["hid"], str) or HID_PATTERN.fullmatch(record["hid"]) is None:
        return None
    ts = record["ts"]
    if type(ts) not in (int, float) or not math.isfinite(ts) or ts < 0:
        return None
    if record["role"] not in ROLES or type(record["excerpt"]) is not bool:
        return None
    if not isinstance(record["body"], str) or not body_fits(record["body"]):
        return None
    if record["media_kind"] not in MEDIA_KINDS or not is_valid_source_date(record["source_date"]):
        return None
    return record


def entry_to_row(record: Dict) -> Tuple:
    return (float(record["ts"]),) + tuple(record[field] for field in ROW_FIELDS[1:])


def row_to_entry(row: Tuple) -> Dict:
    entry = dict(zip(ROW_FIELDS, row))
    entry["v"] = ENTRY_VERSION
    return entry


# --- private paths ------------------------------------------------------------------

def check_private_dir(path: Path) -> bool:
    """True when `path` is a real directory we own with no group/other bits."""
    try:
        info = os.lstat(str(path))
    except OSError:
        return False
    return (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and info.st_uid == os.getuid() and not info.st_mode & 0o077)


def ensure_history_dir(chat_dir: Path) -> Path:
    """Create `<chat_dir>/history/` 0700 if missing (the import CLI only); refuse an unsafe one."""
    history_dir = history_dir_of(ensure_chat_dir(Path(chat_dir)))
    if not history_dir.exists() and not history_dir.is_symlink():
        try:
            os.mkdir(str(history_dir), HISTORY_DIR_MODE)
            os.chmod(str(history_dir), HISTORY_DIR_MODE)
        except FileExistsError:
            pass
    if not check_private_dir(history_dir):
        raise PermissionError("history dir is not a private directory we own")
    return history_dir


def open_private_regular(path: Path) -> Tuple[int, os.stat_result]:
    """Read-only O_NOFOLLOW fd of a regular file we own; raises OSError / PermissionError."""
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError("not a regular file we own")
    except BaseException:
        os.close(fd)
        raise
    return fd, info


def read_all(fd: int, size: int) -> bytes:
    chunks: List[bytes] = []
    remaining = size + 1   # one byte more, so a file that grew past its stat is noticed
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 1024 * 1024))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


# --- reading ------------------------------------------------------------------------

def parse_store_bytes(raw: bytes) -> Tuple[List[Tuple], int]:
    """(rows sorted by (ts, hid), invalid-or-duplicate line count); stops at the entry cap."""
    rows: List[Tuple] = []
    seen_hids = set()
    dropped = 0
    for raw_line in raw.split(b"\n"):
        if not raw_line:
            continue
        if len(rows) >= MAX_IMPORTED_ENTRIES:
            dropped += 1
            continue
        try:
            record = validate_entry(json.loads(raw_line.decode("utf-8")))
        except (UnicodeDecodeError, ValueError, RecursionError):
            record = None
        if record is None or record["hid"] in seen_hids:
            dropped += 1
            continue
        seen_hids.add(record["hid"])
        rows.append(entry_to_row(record))
    rows.sort(key=lambda row: (row[0], row[1]))
    return rows, dropped


def stat_store(chat_dir: Path) -> Optional[os.stat_result]:
    """lstat of the store when its dir and the file look safe, else None (missing or unsafe)."""
    if not check_private_dir(history_dir_of(chat_dir)):
        return None
    try:
        info = os.lstat(str(imported_path(chat_dir)))
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > MAX_IMPORTED_FILE_BYTES:
        return None
    return info


def read_store_rows(chat_dir: Path) -> Tuple[List[Tuple], int, Optional[Tuple[int, int, int]]]:
    """(rows, dropped lines, (inode, size, mtime_ns) or None); an unsafe or missing store is empty."""
    if stat_store(chat_dir) is None:
        return [], 0, None
    try:
        fd, info = open_private_regular(imported_path(chat_dir))
    except (OSError, PermissionError):
        return [], 0, None
    try:
        if info.st_size > MAX_IMPORTED_FILE_BYTES:
            return [], 0, None
        raw = read_all(fd, info.st_size)
    except OSError:
        return [], 0, None
    finally:
        os.close(fd)
    if len(raw) > MAX_IMPORTED_FILE_BYTES:
        return [], 0, None
    rows, dropped = parse_store_bytes(raw)
    return rows, dropped, (info.st_ino, info.st_size, info.st_mtime_ns)


def read_imported_counted(chat_dir: Path) -> Tuple[List[Dict], int]:
    """(valid entries sorted by (ts, hid), how many lines were dropped)."""
    rows, dropped, _ = read_store_rows(chat_dir)
    return [row_to_entry(row) for row in rows], dropped


def read_imported(chat_dir: Path) -> List[Dict]:
    """Valid entries, sorted by (ts, hid); invalid lines dropped; [] when missing or unsafe."""
    return read_imported_counted(chat_dir)[0]


class ImportedHistorySnapshot:
    """One parsed version of the store: rows sorted by (ts, hid), plus its file identity."""

    def __init__(self, rows: List[Tuple], identity: Optional[Tuple[int, int, int]]) -> None:
        self.rows = rows
        self.identity = identity

    def newest_before(self, before_ts: Optional[float], before_hid: Optional[str], count: int) -> List[Dict]:
        """Up to `count` entries with (ts, hid) < (before_ts, before_hid), newest first (all when None)."""
        end = len(self.rows) if before_ts is None else bisect.bisect_left(self.rows, (before_ts, before_hid))
        start = max(0, end - count)
        return [row_to_entry(row) for row in reversed(self.rows[start:end])]


class ImportedHistoryCache:
    """Thread-safe cache of the parsed store, re-read only when (inode, size, mtime_ns) changes."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.snapshots: Dict[str, ImportedHistorySnapshot] = {}

    def get(self, chat_dir: Path) -> ImportedHistorySnapshot:
        key = str(chat_dir)
        info = stat_store(Path(chat_dir))
        identity = None if info is None else (info.st_ino, info.st_size, info.st_mtime_ns)
        with self.lock:
            cached = self.snapshots.get(key)
            if cached is not None and cached.identity == identity:
                return cached
            if identity is None:
                snapshot = ImportedHistorySnapshot([], None)
            else:
                rows, _, read_identity = read_store_rows(Path(chat_dir))
                snapshot = ImportedHistorySnapshot(rows, read_identity)
            self.snapshots = {key: snapshot}   # one chat dir per process; never grows
            return snapshot


# --- writing (the import CLI only) --------------------------------------------------

@contextlib.contextmanager
def history_write_lock(chat_dir: Path) -> Iterator[None]:
    """Hold `flock(LOCK_EX)` on `history/history.lock`; HistoryLockTimeout after LOCK_WAIT_SECONDS."""
    lock_path = history_dir_of(chat_dir) / HISTORY_LOCK_FILENAME
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, HISTORY_FILE_MODE)
    try:
        os.fchmod(fd, HISTORY_FILE_MODE)
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise HistoryLockTimeout("history lock busy")
                time.sleep(LOCK_RETRY_SECONDS)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def encode_store(entries: List[Dict]) -> bytes:
    """Validated, deduplicated (first hid wins), sorted JSONL; raises ValueError on a bad entry or a cap."""
    rows: List[Tuple] = []
    seen_hids = set()
    for record in entries:
        if validate_entry(record) is None:
            raise ValueError("history entry is not valid")
        if record["hid"] in seen_hids:
            continue
        seen_hids.add(record["hid"])
        rows.append(entry_to_row(record))
    if len(rows) > MAX_IMPORTED_ENTRIES:
        raise ValueError("history store would exceed its entry cap")
    rows.sort(key=lambda row: (row[0], row[1]))
    lines = [json.dumps(row_to_entry(row), ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
             + b"\n" for row in rows]
    data = b"".join(lines)
    if len(data) > MAX_IMPORTED_FILE_BYTES:
        raise ValueError("history store would exceed its byte cap")
    return data


def fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_imported(chat_dir: Path, entries: List[Dict]) -> int:
    """Rewrite the whole store atomically; returns its size. Caller holds `history_write_lock`.

    Raises ValueError (invalid entry or over a cap; nothing is written) or OSError.
    """
    data = encode_store(entries)
    history_dir = ensure_history_dir(chat_dir)
    temp_path = history_dir / IMPORTED_TEMP_FILENAME
    try:
        os.unlink(str(temp_path))   # a temp left by a crashed import (we hold the lock)
    except FileNotFoundError:
        pass
    fd = os.open(str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, HISTORY_FILE_MODE)
    try:
        try:
            os.fchmod(fd, HISTORY_FILE_MODE)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(temp_path), str(imported_path(chat_dir)))
    except BaseException:
        try:
            os.unlink(str(temp_path))
        except OSError:
            pass
        raise
    fsync_dir(history_dir)
    return len(data)


def remove_imported(chat_dir: Path) -> Optional[Path]:
    """Move the store to `history/removed-<stamp>.jsonl` (never unlinked); None when there is none.

    Caller holds `history_write_lock`.
    """
    history_dir = history_dir_of(chat_dir)
    if not check_private_dir(history_dir):
        return None
    source = imported_path(chat_dir)
    try:
        info = os.lstat(str(source))
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError("history store is not a regular file")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = history_dir / (REMOVED_FILENAME_FORMAT % stamp)
    suffix = 1
    while target.exists() or target.is_symlink():
        target = history_dir / (REMOVED_FILENAME_FORMAT % ("%s-%d" % (stamp, suffix)))
        suffix += 1
    os.replace(str(source), str(target))
    return target
