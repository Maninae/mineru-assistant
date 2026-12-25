"""Inbound chat spool: the web app's only way to hand a message to the chat daemon.

Each owner action becomes one file `<chat_dir>/inbound/<epoch_ms>-<client_msg_id>.json`
(0600), written to `inbound/.tmp/<same name>` first and `os.replace`d in, so the
daemon's poller only ever sees complete files. The daemon owns consumption
(commit unlinks, malformed files move to `inbound/rejected/`).

Shape (contract 3): {"v": 1, "kind": "text"|"pause"|"unlock"|"media", "client_msg_id",
"text" (text, unlock and media; a media caption may be ""), "received_at", "user_msg_seq"}, plus
for `media` only "attachments": [{"media_id", "kind", "mime", "ext", "size", "duration_s"}]
(app/CLAUDE.md contract #20).

- The chat dir comes only from config; nothing here takes a path from a request.
- `inbound/` and `.tmp/` are created 0700 and refused (PermissionError) when they
  are symlinks, owned by someone else, or grant group/other access.
- An `unlock` file carries a passphrase: never log it, never echo it.
- Names never collide and sort in arrival order: `SPOOL_WRITE_LOCK` (held only
  for the file write, never across a log-lock wait) serializes writers;
  `received_at` is taken inside it and is strictly increasing per process (a
  second item in the same millisecond gets the next millisecond), and a name
  still taken in `inbound/` or `.tmp/` moves on by 1 ms (`os.replace` would
  otherwise overwrite an earlier item).

Python 3.9, stdlib only.
"""

import json
import os
import re
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

# `lib/` sits beside `app/` in the engine clone (same anchoring as unlock_gate.py).
ENGINE_CLONE_ROOT = str(Path(__file__).resolve().parent.parent)
if ENGINE_CLONE_ROOT not in sys.path:
    sys.path.insert(0, ENGINE_CLONE_ROOT)
from lib.chat_event_log import ensure_chat_dir  # noqa: E402

SPOOL_FORMAT_VERSION = 1
INBOUND_DIRNAME = "inbound"
TEMP_DIRNAME = ".tmp"
SPOOL_DIR_MODE = 0o700
SPOOL_FILE_MODE = 0o600
# The daemon rejects anything larger; never write a file it would refuse.
MAX_SPOOL_FILE_BYTES = 32 * 1024

SPOOL_WRITE_LOCK = threading.Lock()
LAST_SPOOL_NAME_MS = [0]   # guarded by SPOOL_WRITE_LOCK
MAX_NAME_COLLISION_STEPS = 1000

SPOOL_KINDS_WITH_TEXT = frozenset({"text", "unlock", "media"})
SPOOL_KINDS = SPOOL_KINDS_WITH_TEXT | {"pause"}
MAX_SPOOL_ATTACHMENTS = 10

# Always fullmatch: `$` alone would accept a trailing newline the daemon rejects.
CLIENT_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{8,64}")


class ChatSpoolError(Exception):
    """A spool write was refused (bad kind/id, oversize, or unsafe directory)."""


def is_valid_client_id(candidate) -> bool:
    """`client_msg_id` / presence `client_id` shape: 8-64 url-safe characters."""
    return isinstance(candidate, str) and CLIENT_ID_PATTERN.fullmatch(candidate) is not None


def ensure_private_subdir(path: Path) -> Path:
    """Create `path` 0700 if missing; refuse a symlink, foreign owner, or loose mode."""
    if not path.exists() and not path.is_symlink():
        path.mkdir(mode=SPOOL_DIR_MODE)
        os.chmod(path, SPOOL_DIR_MODE)
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise PermissionError("spool dir is not a real directory")
    if info.st_uid != os.getuid():
        raise PermissionError("spool dir is owned by another user")
    if info.st_mode & 0o077:
        raise PermissionError("spool dir grants group/other access")
    return path


def build_spool_filename(client_msg_id: str, now_epoch: float) -> str:
    """`<13-digit epoch ms>-<client_msg_id>.json`, so a name sort is arrival order."""
    return spool_filename_for_ms(client_msg_id, int(now_epoch * 1000))


def spool_filename_for_ms(client_msg_id: str, epoch_ms: int) -> str:
    return "%013d-%s.json" % (epoch_ms, client_msg_id)


def write_spool_item(
    chat_dir: Path,
    kind: str,
    client_msg_id: str,
    text: Optional[str] = None,
    user_msg_seq: Optional[int] = None,
    now_epoch: Optional[float] = None,
    attachments: Optional[List[Dict]] = None,
) -> str:
    """Atomically spool one item for the daemon and return its filename.

    Raises:
        ChatSpoolError: unknown kind, bad id, text missing/present for the kind, attachments
            missing/present for the kind (only `media` carries 1-10), or oversize.
        PermissionError / OSError: the chat dir or spool dirs are unsafe or unwritable.
    """
    if kind not in SPOOL_KINDS:
        raise ChatSpoolError("unknown spool kind")
    if not is_valid_client_id(client_msg_id):
        raise ChatSpoolError("bad client_msg_id")
    if (kind in SPOOL_KINDS_WITH_TEXT) != isinstance(text, str):
        raise ChatSpoolError("text required exactly for text, unlock and media")
    if (kind == "media") != isinstance(attachments, list):
        raise ChatSpoolError("attachments required exactly for media")
    if attachments is not None and not 1 <= len(attachments) <= MAX_SPOOL_ATTACHMENTS:
        raise ChatSpoolError("bad attachment count")
    with SPOOL_WRITE_LOCK:
        if now_epoch is None:
            # Taken under the lock and strictly increasing, so name order is arrival order.
            name_ms = max(int(time.time() * 1000), LAST_SPOOL_NAME_MS[0] + 1)
        else:
            name_ms = int(round(now_epoch * 1000))   # explicit clock (tests): used as given
        inbound_dir = ensure_private_subdir(ensure_chat_dir(Path(chat_dir)) / INBOUND_DIRNAME)
        temp_dir = ensure_private_subdir(inbound_dir / TEMP_DIRNAME)
        for _ in range(MAX_NAME_COLLISION_STEPS):
            filename = spool_filename_for_ms(client_msg_id, name_ms)
            if not (inbound_dir / filename).exists() and not (temp_dir / filename).exists():
                break
            name_ms += 1
        else:
            raise ChatSpoolError("no free spool name")
        if now_epoch is None:
            LAST_SPOOL_NAME_MS[0] = name_ms
        received_at = name_ms / 1000.0
        record = {
            "v": SPOOL_FORMAT_VERSION,
            "kind": kind,
            "client_msg_id": client_msg_id,
            "received_at": round(received_at, 3),
            "user_msg_seq": user_msg_seq,
        }
        if text is not None:
            record["text"] = text
        if attachments is not None:
            record["attachments"] = attachments
        encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_SPOOL_FILE_BYTES:
            raise ChatSpoolError("spool item too large")
        write_file_atomically(inbound_dir, temp_dir / filename, filename, encoded)
    return filename


def write_file_atomically(inbound_dir: Path, temp_path: Path, filename: str, encoded: bytes) -> None:
    """0600 temp file, fsync, `os.replace` into `inbound/`, fsync the dir; the temp never survives a failure."""
    fd = os.open(str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, SPOOL_FILE_MODE)
    try:
        try:
            os.fchmod(fd, SPOOL_FILE_MODE)
            view = memoryview(encoded)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(temp_path), str(inbound_dir / filename))
    except BaseException:
        discard_temp_file(temp_path)   # a failed write never leaves a half file (or a passphrase) in .tmp/
        raise
    fsync_directory(inbound_dir)


def discard_temp_file(temp_path: Path) -> None:
    """Unlink our own temp file after a failed write; already gone is fine."""
    try:
        os.unlink(str(temp_path))
    except FileNotFoundError:
        pass


def fsync_directory(directory: Path) -> None:
    """Make the rename durable; best effort (a failed dir fsync is not worth a 500)."""
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)
