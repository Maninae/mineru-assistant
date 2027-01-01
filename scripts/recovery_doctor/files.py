"""Atomic JSON writes, tolerant JSON reads, and the single-instance lock.

Python 3.9 compatible. Every state file goes through `write_json_atomic` (tmp, fsync,
rename), so a power cut leaves either the old file or the new one, never half of one.
"""

import contextlib
import fcntl
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Iterator, List


def write_text_atomic(path: Path, text: str, mode: int = 0o600) -> None:
    """tmp in the same folder + fsync + rename. The tmp name never ends in the target's suffix."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, tmp_name = tempfile.mkstemp(prefix="." + path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, str(path))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)  # our own half-written tmp, never user data
        raise


def write_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    """`write_text_atomic` for a JSON object."""
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n")


def read_json(path: Path) -> Dict[str, Any]:
    """The file's JSON object, or {} when missing, unreadable, or not an object."""
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    """Every parseable object line; a line truncated by a power cut is skipped."""
    rows = []  # type: List[Dict[str, Any]]
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
    except OSError:
        return rows
    return rows


@contextlib.contextmanager
def exclusive_lock(path: Path, blocking: bool) -> Iterator[bool]:
    """Kernel flock on `path`; yields False when non-blocking and someone else holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        yield True
