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
  - `LOG_ROTATOR` (called from the serve loop's tick): once the regular file
    behind stderr (launchd's StandardErrorPath) is over LOG_FILE_SOFT_CAP_BYTES,
    it is renamed to `<path>.1` (replacing the previous `.1`) and a fresh file is
    `dup2`'d onto fd 2 (and fd 1 when it is the same file). launchd only hands
    the process an open fd at spawn, so its setup keeps working and the next
    start appends to the new file. Disk use is bounded to about 2x the cap.
  - If rotation is impossible (no path, rename refused) and the file stays over
    the cap, cookie-less lines stop entirely (one warning per hour); the owner's
    and the app's own lines (unlock outcomes included) keep flowing.

Python 3.9, stdlib only.
"""

import fcntl
import logging
import os
import stat
import sys
import threading
import time
import traceback
from typing import Callable, Optional

MAX_LOGGED_VALUE_CHARS = 200
ANONYMOUS_LOG_BURST = 100
ANONYMOUS_LOG_LINES_PER_SECOND = 2.0
LOG_FILE_SOFT_CAP_BYTES = 32 * 1024 * 1024
# A crash line names at most this many innermost frames (file:line in function), never the exception text.
CRASH_LOG_FRAMES = 4
LOG_SIZE_CHECK_INTERVAL_SECONDS = 1.0
OVER_CAP_WARNING_INTERVAL_SECONDS = 3600.0
LOG_ROTATION_CHECK_INTERVAL_SECONDS = 1.0
ROTATED_LOG_SUFFIX = ".1"
ROTATING_LOG_SUFFIX = ".rotating"
ROTATED_LOG_FILE_MODE = 0o600
F_GETPATH = getattr(fcntl, "F_GETPATH", 50)   # macOS: the path an fd was opened with
F_GETPATH_BUFFER_BYTES = 1024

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


def describe_crash(error: BaseException) -> str:
    """`ClassName at file:line in func < ...`: bounded, and free of request-derived exception text."""
    frames = traceback.extract_tb(error.__traceback__)[-CRASH_LOG_FRAMES:] if error is not None else []
    where = " < ".join("%s:%d in %s" % (frame.filename.rsplit("/", 1)[-1], frame.lineno, frame.name)
                       for frame in reversed(frames))
    return "%s at %s" % (type(error).__name__, where or "?")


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


def path_of_fd(fd: int) -> Optional[str]:
    """The path of the file open on `fd` (macOS F_GETPATH), or None."""
    try:
        raw = fcntl.fcntl(fd, F_GETPATH, bytes(F_GETPATH_BUFFER_BYTES))
    except OSError:
        return None
    path = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
    return path or None


def rotate_log_fd_if_over_cap(fd: int, cap_bytes: int, sibling_fds=(1,)) -> bool:
    """Rename the regular file on `fd` to `<path>.1` and reopen `<path>` onto `fd` once it is over `cap_bytes`.

    `sibling_fds` that refer to the same file are moved too. Returns True when it rotated.
    """
    try:
        info = os.fstat(fd)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_size <= cap_bytes:
        return False
    path = path_of_fd(fd)
    if path is None:
        return False
    if path.endswith(ROTATED_LOG_SUFFIX):
        return False   # fd 2 is already on a rotated name (a double fault): never walk to `.1.1`
    rotated_path, fresh_path = path + ROTATED_LOG_SUFFIX, path + ROTATING_LOG_SUFFIX
    try:
        if os.stat(path).st_ino != info.st_ino:
            return False   # the path no longer names our file (rotated by someone else)
        try:
            os.unlink(fresh_path)   # a leftover from a crash mid-rotation (unlink never follows a symlink)
        except FileNotFoundError:
            pass
        # The fresh file is opened BEFORE anything is renamed: if it cannot be, nothing has moved,
        # so the next check does not see `<path>.1` as "our" file and walk to `.1.1`.
        new_fd = os.open(fresh_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         ROTATED_LOG_FILE_MODE)
    except OSError:
        return False
    try:
        os.replace(path, rotated_path)
        try:
            os.replace(fresh_path, path)
        except OSError:
            os.replace(rotated_path, path)   # put the live file back; the fresh one is discarded below
            raise
        os.chmod(rotated_path, ROTATED_LOG_FILE_MODE)   # a launchd-created file starts 0644
    except OSError:
        os.close(new_fd)
        try:
            os.unlink(fresh_path)
        except OSError:
            pass
        return False
    try:
        same_file_siblings = []
        for sibling in sibling_fds:
            try:
                if os.fstat(sibling).st_ino == info.st_ino:
                    same_file_siblings.append(sibling)
            except OSError:
                continue
        for target in [fd] + same_file_siblings:
            os.dup2(new_fd, target)
    finally:
        os.close(new_fd)
    return True


class StderrLogRotator:
    """Checks the stderr log file at most once per LOG_ROTATION_CHECK_INTERVAL_SECONDS (serve-loop tick)."""

    def __init__(self, cap_bytes: int = LOG_FILE_SOFT_CAP_BYTES, clock: Callable[[], float] = time.monotonic) -> None:
        self.cap_bytes = cap_bytes
        self.clock = clock
        self.checked_at: Optional[float] = None
        self.lock = threading.Lock()

    def maybe_rotate(self) -> bool:
        with self.lock:
            now = self.clock()
            if self.checked_at is not None and now - self.checked_at < LOG_ROTATION_CHECK_INTERVAL_SECONDS:
                return False
            self.checked_at = now
            try:
                for stream in (sys.stdout, sys.stderr):
                    stream.flush()
                fd = sys.stderr.fileno()
            except (AttributeError, OSError, ValueError):
                return False
            rotated = rotate_log_fd_if_over_cap(fd, self.cap_bytes)
        if rotated:
            logger.warning("log file passed %d MB; the previous one is kept as %s", self.cap_bytes // (1024 * 1024),
                           ROTATED_LOG_SUFFIX)
        return rotated


LOG_ROTATOR = StderrLogRotator()


def tighten_stderr_log_mode() -> None:
    """Startup: make the regular file behind stderr 0600 (launchd creates StandardErrorPath 0644)."""
    try:
        fd = sys.stderr.fileno()
        if stat.S_ISREG(os.fstat(fd).st_mode):
            os.fchmod(fd, ROTATED_LOG_FILE_MODE)
    except (AttributeError, OSError, ValueError):
        pass
