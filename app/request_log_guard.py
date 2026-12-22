"""Bounds on what a request can write to the web app's log (stderr, a launchd file).

Threat: a peer without the unlock cookie can send as many requests as it likes,
each with a 64 KB request line or header. Logged verbatim, that filled the disk
at ~100 MB/s. Rules:
  - `loggable(value)`: every request-derived value (request line, Host,
    Content-Type, Origin, path) is cut to MAX_LOGGED_VALUE_CHARS, then control
    characters become `\\xNN` and non-ASCII a backslash escape, so one line stays
    one printable line well under 1 KB.
  - `ANONYMOUS_LOG_BUDGET`: lines caused by requests without a valid cookie
    (access lines, rejections, dropped connections) share one token bucket
    (burst ANONYMOUS_LOG_BURST, refill ANONYMOUS_LOG_LINES_PER_SECOND). A
    suppressed run is summarized in one line when logging resumes.
  - Once the stderr log file is over LOG_FILE_SOFT_CAP_BYTES, cookie-less lines
    stop entirely (one warning per hour) until the file is rotated. Nothing is
    ever truncated: the owner's and the app's own lines keep flowing.

Python 3.9, stdlib only.
"""

import logging
import os
import stat
import sys
import threading
import time
from typing import Callable, Optional

MAX_LOGGED_VALUE_CHARS = 200
ANONYMOUS_LOG_BURST = 100
ANONYMOUS_LOG_LINES_PER_SECOND = 2.0
LOG_FILE_SOFT_CAP_BYTES = 32 * 1024 * 1024
LOG_SIZE_CHECK_INTERVAL_SECONDS = 1.0
OVER_CAP_WARNING_INTERVAL_SECONDS = 3600.0

# A raw ESC byte would reach the terminal of whoever reads the log.
LOG_CONTROL_CHAR_ESCAPES = {code: "\\x%02x" % code for code in list(range(0x20)) + [0x7F]}

logger = logging.getLogger("mineru_app")


def escape_for_log(text: str) -> str:
    """Control characters as \\xNN and non-ASCII as backslash escapes: a log line stays one printable line."""
    return text.translate(LOG_CONTROL_CHAR_ESCAPES).encode("ascii", "backslashreplace").decode("ascii")


def loggable(value: object, limit: int = MAX_LOGGED_VALUE_CHARS) -> str:
    """`value` cut to `limit` characters (with a note of how much was cut), then escaped.

    Escaping can grow a character to 10 bytes, so the escaped text is cut again at 2x `limit`.
    """
    text = "" if value is None else str(value)
    suffix = "...(+%d chars)" % (len(text) - limit) if len(text) > limit else ""
    escaped = escape_for_log(text[:limit])
    if len(escaped) > 2 * limit:
        escaped = escaped[: 2 * limit]
    return escaped + suffix


def stderr_log_file_size() -> Optional[int]:
    """Size of the regular file behind stderr (launchd's StandardErrorPath), else None (tty, pipe, none)."""
    try:
        info = os.fstat(sys.stderr.fileno())
    except (AttributeError, OSError, ValueError):
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


class AnonymousLogBudget:
    """Token bucket shared by every log line a cookie-less request can cause."""

    def __init__(self, burst: int = ANONYMOUS_LOG_BURST, per_second: float = ANONYMOUS_LOG_LINES_PER_SECOND,
                 clock: Callable[[], float] = time.monotonic,
                 log_size: Callable[[], Optional[int]] = stderr_log_file_size) -> None:
        self.burst = burst
        self.per_second = per_second
        self.clock = clock
        self.log_size = log_size
        self.lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.tokens = float(self.burst)
            self.refilled_at = self.clock()
            self.suppressed = 0
            self.size_checked_at = None
            self.over_cap = False
            self.over_cap_warned_at = None

    def check_size_locked(self, now: float) -> None:
        if self.size_checked_at is not None and now - self.size_checked_at < LOG_SIZE_CHECK_INTERVAL_SECONDS:
            return
        self.size_checked_at = now
        size = self.log_size()
        self.over_cap = size is not None and size > LOG_FILE_SOFT_CAP_BYTES

    def take(self) -> Optional[int]:
        """None: drop this line. Otherwise how many lines were dropped just before it (0 usually)."""
        with self.lock:
            now = self.clock()
            self.check_size_locked(now)
            if self.over_cap:
                self.suppressed += 1
                if self.over_cap_warned_at is None or now - self.over_cap_warned_at > OVER_CAP_WARNING_INTERVAL_SECONDS:
                    self.over_cap_warned_at = now
                    logger.warning("log file over %d MB: lines from cookie-less requests are off until it is rotated",
                                   LOG_FILE_SOFT_CAP_BYTES // (1024 * 1024))
                return None
            self.tokens = min(float(self.burst), self.tokens + (now - self.refilled_at) * self.per_second)
            self.refilled_at = now
            if self.tokens < 1.0:
                self.suppressed += 1
                return None
            self.tokens -= 1.0
            dropped, self.suppressed = self.suppressed, 0
            return dropped


ANONYMOUS_LOG_BUDGET = AnonymousLogBudget()


def log_for_request(target_logger: logging.Logger, is_owner: bool, level: int, message: str, *args) -> None:
    """Log one request-caused line: the owner's always, a cookie-less one only within the budget.

    Callers pass request-derived values through `loggable` first.
    """
    if not is_owner:
        dropped = ANONYMOUS_LOG_BUDGET.take()
        if dropped is None:
            return
        if dropped:
            target_logger.warning("%d log lines from cookie-less requests were suppressed (rate limit)", dropped)
    target_logger.log(level, message, *args)
