"""Bounded command execution and file reading, shared by every collector.

Python 3.9 compatible (see config.py).

- Commands go through the health watchdog's `run_with_deadline` (poll, TERM, KILL,
  then ABANDON a child stuck in the kernel), so no child can hang the scan.
- Reads of paths the scan does not control (indicator targets) go through a bounded
  `/usr/bin/head` child for the same reason: opening a privacy-protected file can
  block forever inside open().
- Hashing reads in-process: callers only hash files in directories that are not
  privacy-protected, and the collector thread itself runs under a deadline.
"""

import hashlib
import os
import stat
from pathlib import Path
from typing import List, Optional, Tuple

from health_watchdog.subprocess_deadline import CommandOutcome, run_with_deadline
from security_scan.removable_volumes import guard_path, lands_on_removable_volume
from security_scan.config import (
    FILE_READ_DEADLINE_SECONDS,
    MAX_HASHED_FILE_BYTES,
    MAX_TEXT_READ_BYTES,
    QUICK_COMMAND_DEADLINE_SECONDS,
)

HEAD_BIN = "/usr/bin/head"
HASH_CHUNK_BYTES = 1024 * 1024
OVERSIZE_HASH_MARKER = "oversize"


def run_command(argv: List[str], deadline_seconds: float = QUICK_COMMAND_DEADLINE_SECONDS) -> CommandOutcome:
    """Run argv (no shell) under a deadline; see run_with_deadline for the outcome fields."""
    return run_with_deadline(argv, deadline_seconds, env=command_environment())


def command_environment() -> dict:
    """Our environment with a stable locale so parsers see English, dot-decimal output."""
    environment = dict(os.environ)
    environment["LC_ALL"] = "C"
    environment["LANG"] = "C"
    return environment


def describe_failure(outcome: CommandOutcome) -> str:
    """One line saying why a command produced no usable output."""
    command_name = os.path.basename(outcome.argv[0]) if outcome.argv else "?"
    if outcome.status == "timeout":
        suffix = " (child abandoned after SIGKILL)" if outcome.abandoned else ""
        return "%s timed out after %.0fs%s" % (command_name, outcome.elapsed_seconds, suffix)
    if outcome.status == "error":
        return "%s could not start: %s" % (command_name, outcome.error)
    first_error_line = (outcome.stderr or "").strip().splitlines()[:1]
    return "%s exited %s%s" % (
        command_name, outcome.returncode, (": " + first_error_line[0][:200]) if first_error_line else "")


def sha256_of_file(path: Path) -> str:
    """Hex sha256 of a regular file; files over the size cap hash as "oversize:<size>".

    Raises OSError when the file cannot be read (callers record it as a failed source),
    including RemovableVolumePathError for anything on a removable volume (never touched).
    """
    guard_path(path)
    size = path.stat().st_size
    if size > MAX_HASHED_FILE_BYTES:
        return "%s:%d" % (OVERSIZE_HASH_MARKER, size)
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_text_in_process(path: Path, max_bytes: int = MAX_TEXT_READ_BYTES) -> str:
    """Up to max_bytes of a small text file we expect to be readable (UTF-8, errors replaced)."""
    guard_path(path)
    with open(path, "rb") as handle:
        return handle.read(max_bytes).decode("utf-8", errors="replace")


def read_text_bounded(path: Path, max_bytes: int = MAX_TEXT_READ_BYTES) -> Tuple[Optional[str], str]:
    """Read up to max_bytes through a bounded `head -c` child.

    Returns:
        (text, "") on success, (None, reason) when the read failed or hung.
    """
    if lands_on_removable_volume(path):
        return None, "skipped: on a removable volume"
    outcome = run_with_deadline([HEAD_BIN, "-c", str(max_bytes), str(path)], FILE_READ_DEADLINE_SECONDS)
    if not outcome.succeeded:
        return None, describe_failure(outcome)
    return outcome.stdout, ""


def file_mode_octal(path: Path) -> str:
    """Permission bits as a 4-digit octal string, e.g. "0600" (lstat: a symlink is not followed)."""
    guard_path(path)
    return "%04o" % stat.S_IMODE(os.lstat(str(path)).st_mode)


def display_path(path: Path) -> str:
    """Path with the home directory shown as `~`, so snapshots carry no account name."""
    text = str(path)
    home = str(Path.home())
    if text == home:
        return "~"
    if text.startswith(home + "/"):
        return "~" + text[len(home):]
    return text
