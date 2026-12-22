"""A small, private, append-only record of passphrase-gate outcomes: `<state>/unlock-outcomes.log`.

The main log (stderr) is shared with every request and rotates at 32 MB, so a
patient peer could push unlock evidence out of it. This file only ever receives
unlock outcomes (success, each counted failure, each lockout start), which the
lockout itself rate limits (after the first few failures, at most one guess per
backoff window, up to one an hour), so it cannot be flooded in practice.

- One line per outcome: `<UTC ISO time> <message>`. Never the passphrase.
- 0600, opened `O_APPEND | O_NOFOLLOW | O_NONBLOCK` (a planted FIFO never blocks the
  unlock); anything but a regular file owned by us is refused, a symlink included.
- Past MAX_OUTCOME_LOG_BYTES it is renamed to `.1` (one generation, also 0600); a
  failed rotation is logged and the line is still appended.
- A failed write is reported on the main log by exception class only; it never
  fails the unlock request.

Python 3.9, stdlib only.
"""

import logging
import os
import stat
import threading
import time
from pathlib import Path

import config

logger = logging.getLogger(__name__)

OUTCOME_LOG_FILENAME = "unlock-outcomes.log"
OUTCOME_LOG_FILE_MODE = 0o600
MAX_OUTCOME_LOG_BYTES = 256 * 1024
ROTATED_SUFFIX = ".1"
OUTCOME_LOG_LOCK = threading.Lock()


def outcome_log_path() -> Path:
    """Resolved at call time so a test (or a relocated state dir) is honoured."""
    return Path(config.STATE_DIR) / OUTCOME_LOG_FILENAME


def record_unlock_outcome(message: str) -> None:
    """Append one line; rotate to `.1` first when the file is over the cap."""
    path = outcome_log_path()
    line = ("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message)).encode("ascii", "replace")
    with OUTCOME_LOG_LOCK:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as mkdir_error:
            logger.error("unlock outcome log write failed (%s)", type(mkdir_error).__name__)
            return
        rotate_if_over_cap(path)
        try:
            fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                         OUTCOME_LOG_FILE_MODE)
        except OSError as open_error:
            logger.error("unlock outcome log write failed (%s)", type(open_error).__name__)
            return
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                logger.error("unlock outcome log write failed (NotARegularFile)")
                return
            os.fchmod(fd, OUTCOME_LOG_FILE_MODE)
            os.write(fd, line)
        except OSError as write_error:
            logger.error("unlock outcome log write failed (%s)", type(write_error).__name__)
        finally:
            os.close(fd)


def rotate_if_over_cap(path: Path) -> None:
    """Caller holds OUTCOME_LOG_LOCK. `path` -> `.1` past the cap; a failure is logged, never raised."""
    try:
        info = os.lstat(str(path))
    except FileNotFoundError:
        return
    except OSError as stat_error:
        logger.error("unlock outcome log rotation failed (%s)", type(stat_error).__name__)
        return
    if not stat.S_ISREG(info.st_mode) or info.st_size <= MAX_OUTCOME_LOG_BYTES:
        return
    rotated = str(path) + ROTATED_SUFFIX
    try:
        os.replace(str(path), rotated)
        os.chmod(rotated, OUTCOME_LOG_FILE_MODE)
    except OSError as rotate_error:
        logger.error("unlock outcome log rotation failed (%s); appending anyway", type(rotate_error).__name__)
