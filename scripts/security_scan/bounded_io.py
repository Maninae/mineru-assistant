"""Bounded command execution and file reading, shared by every collector.

Python 3.9 compatible (see config.py).

- Commands go through the health watchdog's `run_with_deadline` (poll, TERM, KILL,
  then ABANDON a child stuck in the kernel), always from `/` with a minimal fixed
  environment, and always by absolute path (never looked up through PATH).
- Reads of paths the scan does not control (indicator targets) go through a bounded
  `/usr/bin/head` child for the same reason: opening a privacy-protected file can
  block forever inside open().
- Hashing reads in-process: callers only hash files in directories that are not
  privacy-protected, and the collector thread itself runs under a deadline.
"""

import hashlib
import os
import stat
import time
from pathlib import Path
from typing import List, Optional, Tuple

from health_watchdog.subprocess_deadline import CommandOutcome, run_with_deadline
from security_scan.removable_volumes import guard_path, is_on_removable_volume
from security_scan.config import (
    FILE_READ_DEADLINE_SECONDS,
    MAX_HASHED_FILE_BYTES,
    MAX_TEXT_READ_BYTES,
    QUICK_COMMAND_DEADLINE_SECONDS,
)

HEAD_BIN = "/usr/bin/head"
# Every child runs from / with only these variables (see command_environment).
SAFE_COMMAND_CWD = "/"
SAFE_COMMAND_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
ALLOWED_ENVIRONMENT_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "USER")
# The app-bundled tailscale binary starts its GUI instead of the CLI when TERM is unset (as under launchd).
SAFE_TERM = "dumb"
HASH_CHUNK_BYTES = 1024 * 1024
OVERSIZE_HASH_MARKER = "oversize"


def run_command(argv: List[str], deadline_seconds: float = QUICK_COMMAND_DEADLINE_SECONDS) -> CommandOutcome:
    """Run argv (no shell) under a deadline, from SAFE_COMMAND_CWD with the minimal environment."""
    return run_with_deadline(argv, deadline_seconds, env=command_environment(), cwd=SAFE_COMMAND_CWD)


def command_environment() -> dict:
    """A fixed minimal environment: system PATH, HOME, C locale (nothing inherited from the caller).

    Variables such as GIT_DIR, DYLD_INSERT_LIBRARIES, or a PATH holding workspace folders
    could make a child read attacker configuration or run attacker code, so none pass through.
    """
    environment = {"PATH": SAFE_COMMAND_PATH, "HOME": os.environ.get("HOME") or str(Path.home()), "LANG": "C", "LC_ALL": "C",
                   "TERM": SAFE_TERM}
    for key in ("TMPDIR", "USER"):
        if os.environ.get(key):
            environment[key] = os.environ[key]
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

    For content that is only compared, never executed. Programs and scripts that something runs
    use sha256_of_executable (no size cap).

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


# Per-file wall-clock limit for stream-hashing an executable (no size cap); also bounded by the
# collector's own deadline.
EXECUTABLE_HASH_DEADLINE_SECONDS = 30.0


class ExecutableHashTimeout(OSError):
    """Raised when an executable's stream hash runs out of time (recorded as a collector error)."""


def sha256_of_executable(path: Path) -> str:
    """Hex sha256 of a program or script something will execute, whatever its size.

    - No size cap and no size-only fallback: a same-size replacement of a large binary must change
      the digest. Read in HASH_CHUNK_BYTES chunks, never held in memory.
    - Regular files only: opened O_NOFOLLOW | O_NONBLOCK and checked with fstat, so a FIFO or
      device never blocks the scan. Never on a removable volume (RemovableVolumePathError).
    - Raises ExecutableHashTimeout (an OSError) past EXECUTABLE_HASH_DEADLINE_SECONDS.
    """
    guard_path(path)
    deadline = time.monotonic() + EXECUTABLE_HASH_DEADLINE_SECONDS
    descriptor = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError("not a regular file: %s" % path)
        digest = hashlib.sha256()
        while True:
            if time.monotonic() > deadline:
                raise ExecutableHashTimeout("hashing %s took longer than %.0fs" % (path, EXECUTABLE_HASH_DEADLINE_SECONDS))
            chunk = os.read(descriptor, HASH_CHUNK_BYTES)
            if not chunk:
                return digest.hexdigest()
            digest.update(chunk)
    finally:
        os.close(descriptor)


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
    if is_on_removable_volume(path):
        return None, "skipped: on a removable volume"
    outcome = run_with_deadline([HEAD_BIN, "-c", str(max_bytes), str(path)], FILE_READ_DEADLINE_SECONDS,
                                env=command_environment(), cwd=SAFE_COMMAND_CWD)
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
