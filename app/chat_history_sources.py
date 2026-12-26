"""Live-side source for `GET /api/chat/history`: older conversation events from the log and its archives.

Files: `<chat_dir>/events.jsonl` plus every `<chat_dir>/archive/events-<YYYYmmdd>-<HHMMSS>-seq<N>.jsonl`
(written by `lib/chat_event_log.py` compaction; any other name, a symlink, a foreign or
non-regular file, or an archive dir that is not private is ignored).

What a history row is (`is_history_event`): `user_msg`, `bubble_final`, `delivery`, `media`, and a
`notice` whose body is a non-empty string or whose meta carries `transcript`. Lock-only notices,
delivery markers, acks and every ephemeral type never come back.

How `newest_live_before(chat_dir, before_seq, want)` stays bounded:
  - Each file is parsed once into rows `(seq, ts, raw_line)` sorted by seq (raw bytes, not dicts,
    so the cache costs about the file size). Seqs are globally unique, so a seq seen in two files
    (archives overlap: each holds the kept suffix of the one before) is one event.
  - Files are visited newest first (live, then archives by N descending) and each adds at most
    `want` rows below the cursor; the walk stops once `want` rows newer than the next archive's N
    are in hand, since no older archive can hold anything newer.
  - Archive parses are cached (key: path + inode + size + mtime_ns; LRU, ARCHIVE_CACHE_MAX_BYTES
    of raw lines). A small range index (min/max seq per archive) survives eviction, so an archive
    entirely at or above the cursor is skipped unparsed. Compaction prepends the newest lock event
    to the file it keeps; that first line is a copy of an event in an older file, so it is left out
    of the range (the oldest archive is never skipped, so nothing is lost).
  - At most COLD_PARSE_BUDGET_BYTES (128 MiB) of uncached archive bytes are parsed per request
    (always at least one file); past it `HistoryBusy` (the route answers 503 + Retry-After) and the
    next request continues where the cache and range index left off. Only a successful parse is
    charged.
  - An archive that cannot be used (over MAX_LOG_FILE_BYTES, unreadable) is remembered by identity
    (path + inode + size + mtime_ns + ctime_ns), logged once per file version by name at WARNING,
    and skipped, so it can never make older pages unreachable. It is tried again as soon as the
    file changes (a chmod repair changes ctime) or after UNUSABLE_RETRY_SECONDS (10 min, for a
    transient error like EMFILE). A live log that cannot be used is handled the same way and the
    archives still page.
  - Memory: the archive cache holds about ARCHIVE_CACHE_MAX_BYTES of raw lines, but Python's
    per-object overhead makes the process footprint larger (measured: ~90 MB RSS for a full
    cache), and the imported-store cache (`lib/chat_history_store`) has no cost model beyond the
    store's own 64 MiB / 200000-entry caps (~250 MB RSS when full). Both fit the always-on Mac.
  - A line over the event log's own cap (512 KiB) is skipped, so one item can never exceed it.
  - A file over MAX_LOG_FILE_BYTES is not parsed (compaction keeps the live log near 4 MiB, so
    this only trips on a damaged store); at most MAX_ARCHIVE_FILES archives are read.

Nothing here logs conversation text. Python 3.9, stdlib only.
"""

import bisect
import collections
import json
import math
import os
import re
import stat
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import logging

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
from lib import chat_event_log

ARCHIVE_NAME_PATTERN = re.compile(r"events-[0-9]{8}-[0-9]{6}-seq([0-9]{1,16})\.jsonl")
MAX_ARCHIVE_FILES = 4096
MAX_LOG_FILE_BYTES = 32 * 1024 * 1024
ARCHIVE_CACHE_MAX_BYTES = 64 * 1024 * 1024
# Uncached archive bytes one request may parse. The parser runs at roughly 350 MiB/s here and a
# normal archive is the whole live log at archiving time (~4 MiB), so 128 MiB is ~0.4 s of work,
# about 30 archives: a cold walk through a long history needs a 503 round only past that, never
# one per archive (the client's backoff would turn each round into seconds of waiting).
COLD_PARSE_BUDGET_BYTES = 128 * 1024 * 1024
ROW_OVERHEAD_BYTES = 64   # rough per-row bookkeeping counted against the cache budget

logger = logging.getLogger(__name__)

# A remembered unusable archive (or live log) is tried again after this long, so a transient
# failure (EMFILE under load) or a repair that changes only ctime recovers without a restart.
UNUSABLE_RETRY_SECONDS = 600.0

HISTORY_EVENT_TYPES = frozenset({"user_msg", "bubble_final", "delivery", "media"})

Row = Tuple[int, float, bytes]   # (seq, ts, raw JSON line without the newline)


class HistoryBusy(Exception):
    """This request's cold-parse budget is spent; retry shortly (the cache keeps the progress)."""


class HistoryUnavailable(Exception):
    """A log file is too large or unreadable to page safely."""


def is_history_event(event: Dict) -> bool:
    """True for the conversation rows the history route returns (module docstring)."""
    event_type = event.get("type")
    if event_type in HISTORY_EVENT_TYPES:
        return True
    if event_type != "notice":
        return False
    body = event.get("body")
    if isinstance(body, str) and body:
        return True
    meta = event.get("meta")
    return isinstance(meta, dict) and "transcript" in meta


def usable_seq_and_ts(event: Dict) -> Optional[Tuple[int, float]]:
    seq, ts = event.get("seq"), event.get("ts")
    if type(seq) is not int or seq < 0 or type(ts) not in (int, float) or not math.isfinite(ts):
        return None
    return seq, float(ts)


class LogFileRows:
    """One parsed log file: history rows sorted by seq, plus its identity and seq range."""

    def __init__(self, identity: Tuple[int, int, int], rows: List[Row], range_min: Optional[int],
                 range_max: Optional[int]) -> None:
        self.identity = identity
        self.rows = rows
        self.seqs = [row[0] for row in rows]
        self.range_min = range_min   # lowest history seq, ignoring a prepended lock line
        self.range_max = range_max
        self.cost = sum(len(row[2]) + ROW_OVERHEAD_BYTES for row in rows)

    def newest_below(self, before_seq: int, count: int) -> List[Row]:
        end = bisect.bisect_left(self.seqs, before_seq)
        return list(reversed(self.rows[max(0, end - count):end]))


def file_identity(info: os.stat_result) -> Tuple[int, int, int]:
    return info.st_ino, info.st_size, info.st_mtime_ns


def unusable_identity(info: os.stat_result) -> Tuple[int, int, int, int]:
    """Identity for the unusable memory: ctime too, so a chmod or chown repair counts as a change."""
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def safe_regular_file_info(path: Path) -> Optional[os.stat_result]:
    """lstat of a regular, non-symlink file we own, else None."""
    try:
        info = os.lstat(str(path))
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        return None
    return info


def read_owned_file(path: Path) -> Tuple[bytes, Tuple[int, int, int]]:
    """Whole file (O_NOFOLLOW, regular, ours, <= MAX_LOG_FILE_BYTES) and its identity."""
    try:
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        raise
    except OSError as open_error:
        raise HistoryUnavailable(type(open_error).__name__)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise HistoryUnavailable("not a regular file we own")
        if info.st_size > MAX_LOG_FILE_BYTES:
            raise HistoryUnavailable("log file too large")
        chunks, remaining = [], info.st_size
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks), file_identity(info)
    finally:
        os.close(fd)


def parse_log_file(path: Path) -> LogFileRows:
    """Parse one log file into history rows (complete lines only, junk skipped, seqs deduplicated)."""
    raw, identity = read_owned_file(path)
    rows_by_seq: Dict[int, Row] = {}
    first_line_seq: Optional[int] = None
    first_line_is_lock = False
    for index, raw_line in enumerate(raw.split(b"\n")[:-1]):   # the last piece has no newline
        if len(raw_line) >= chat_event_log.MAX_EVENT_LINE_BYTES:
            continue   # no writer emits a longer line; one would let a single item blow the page cap
        try:
            event = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        seq_and_ts = usable_seq_and_ts(event)
        if seq_and_ts is None:
            continue
        if first_line_seq is None:
            first_line_seq = seq_and_ts[0]
            first_line_is_lock = index == 0 and isinstance(event.get("meta"), dict) and "lock" in event["meta"]
        if is_history_event(event) and seq_and_ts[0] not in rows_by_seq:
            rows_by_seq[seq_and_ts[0]] = (seq_and_ts[0], seq_and_ts[1], raw_line)
    rows = [rows_by_seq[seq] for seq in sorted(rows_by_seq)]
    range_seqs = [row[0] for row in rows if not (first_line_is_lock and row[0] == first_line_seq)]
    range_min = range_seqs[0] if range_seqs else None
    range_max = rows[-1][0] if rows else None
    return LogFileRows(identity, rows, range_min, range_max)


def private_dir_ok(path: Path) -> bool:
    try:
        info = os.lstat(str(path))
    except OSError:
        return False
    return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077)


def list_archives(chat_dir: Path) -> List[Tuple[int, Path, os.stat_result]]:
    """(N, path, lstat) for every well-named, safe archive, newest (largest N) first."""
    archive_dir = Path(chat_dir) / chat_event_log.ARCHIVE_DIRNAME
    if not private_dir_ok(archive_dir):
        return []
    found = []
    try:
        names = [entry.name for entry in os.scandir(str(archive_dir))]
    except OSError:
        return []
    for name in names:
        match = ARCHIVE_NAME_PATTERN.fullmatch(name)
        if match is None:
            continue
        info = safe_regular_file_info(archive_dir / name)
        if info is not None:
            found.append((int(match.group(1)), archive_dir / name, info))
    found.sort(key=lambda item: (item[0], item[1].name), reverse=True)
    return found[:MAX_ARCHIVE_FILES]


def is_still_unusable(remembered: Optional[Tuple[Tuple[int, int, int, int], float]],
                      info: os.stat_result) -> bool:
    """True while a remembered failure applies: same file version and not yet expired."""
    if remembered is None:
        return False
    return remembered[0] == unusable_identity(info) and time.monotonic() - remembered[1] < UNUSABLE_RETRY_SECONDS


class HistorySourceReader:
    """The archive LRU, the range index and the live-file slot; one per process (thread-safe)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.archives: "collections.OrderedDict[str, LogFileRows]" = collections.OrderedDict()
        self.ranges: Dict[str, Tuple[Tuple[int, int, int], Optional[int], Optional[int]]] = {}
        self.live: Optional[Tuple[str, LogFileRows]] = None
        # Archives that could not be used (too large, unreadable): path -> (identity incl. ctime,
        # monotonic time marked). Skipped, never re-charged, until the file changes or the entry expires.
        self.unusable: Dict[str, Tuple[Tuple[int, int, int, int], float]] = {}
        self.unusable_live: Optional[Tuple[Tuple[int, int, int, int], float]] = None

    def cached_archive_bytes(self) -> int:
        return sum(parsed.cost for parsed in self.archives.values())

    def live_rows(self, chat_dir: Path) -> Optional[LogFileRows]:
        path = Path(chat_dir) / chat_event_log.LOG_FILENAME
        info = safe_regular_file_info(path)
        if info is None:
            return None
        if self.live is not None and self.live[0] == str(path) and self.live[1].identity == file_identity(info):
            return self.live[1]
        if is_still_unusable(self.unusable_live, info):
            return None
        try:
            parsed = parse_log_file(path)
        except FileNotFoundError:
            return None
        except HistoryUnavailable as unusable_error:
            # Serve what the archives hold rather than failing every page; logged once per version.
            previous = self.unusable_live
            self.unusable_live = (unusable_identity(info), time.monotonic())
            if previous is None or previous[0] != self.unusable_live[0]:
                logger.warning("chat history: live log unusable (%s); paging archives only",
                               unusable_error)
            return None
        self.live = (str(path), parsed)
        return parsed

    def cached_archive(self, path: Path, info: os.stat_result) -> Optional[LogFileRows]:
        parsed = self.archives.get(str(path))
        if parsed is None or parsed.identity != file_identity(info):
            return None
        self.archives.move_to_end(str(path))
        return parsed

    def remember_archive(self, path: Path, parsed: LogFileRows) -> None:
        self.ranges[str(path)] = (parsed.identity, parsed.range_min, parsed.range_max)
        self.archives[str(path)] = parsed
        self.archives.move_to_end(str(path))
        while self.archives and self.cached_archive_bytes() > ARCHIVE_CACHE_MAX_BYTES:
            self.archives.popitem(last=False)
        if len(self.ranges) > 2 * MAX_ARCHIVE_FILES:
            self.ranges.clear()   # archives were rotated away en masse; rebuild lazily

    def mark_unusable(self, path: Path, info: os.stat_result, reason: str) -> None:
        """Remember an archive that cannot be paged (by identity) and log its name once."""
        if len(self.unusable) > 2 * MAX_ARCHIVE_FILES:
            self.unusable.clear()
        previous = self.unusable.get(str(path))
        self.unusable[str(path)] = (unusable_identity(info), time.monotonic())
        if previous is None or previous[0] != unusable_identity(info):   # once per file version
            logger.warning("chat history: archive %s unusable (%s); skipped (%d skipped so far)",
                           path.name, reason, len(self.unusable))

    def known_range(self, path: Path, info: os.stat_result) -> Optional[Tuple[Optional[int], Optional[int]]]:
        entry = self.ranges.get(str(path))
        if entry is None or entry[0] != file_identity(info):
            return None
        return entry[1], entry[2]

    def newest_live_before(self, chat_dir: Path, before_seq: int, want: int) -> List[Row]:
        """Up to `want` history rows with seq < before_seq, newest first (rules in the module docstring)."""
        with self.lock:
            return self.collect(Path(chat_dir), before_seq, want)

    def collect(self, chat_dir: Path, before_seq: int, want: int) -> List[Row]:
        taken: Dict[int, Row] = {}

        def add(rows: List[Row]) -> None:
            for row in rows:
                taken.setdefault(row[0], row)
            if len(taken) > want:   # only the newest `want` can ever be returned
                for seq in sorted(taken, reverse=True)[want:]:
                    del taken[seq]

        live = self.live_rows(chat_dir)
        if live is not None:
            add(live.newest_below(before_seq, want))
        archives = list_archives(chat_dir)
        cold_bytes = 0
        for position, (newest_seq, path, info) in enumerate(archives):
            newest_taken = sorted(taken, reverse=True)[:want]
            if len(newest_taken) >= want and newest_taken[-1] > newest_seq:
                break   # nothing in this or any older archive is newer than what we hold
            is_oldest = position == len(archives) - 1
            known = self.known_range(path, info)
            if known is not None and not is_oldest and (known[0] is None or known[0] >= before_seq):
                continue   # entirely at or above the cursor (or empty): skip without parsing
            if is_still_unusable(self.unusable.get(str(path)), info):
                continue   # known bad at this exact version, recently: skipped, never charged again
            parsed = self.cached_archive(path, info)
            if parsed is None:
                if info.st_size > MAX_LOG_FILE_BYTES:
                    self.mark_unusable(path, info, "too large")
                    continue
                if cold_bytes > 0 and cold_bytes + info.st_size > COLD_PARSE_BUDGET_BYTES:
                    raise HistoryBusy()
                try:
                    parsed = parse_log_file(path)
                except FileNotFoundError:
                    continue   # rotated away since the listing
                except HistoryUnavailable as unusable_error:
                    self.mark_unusable(path, info, str(unusable_error))
                    continue
                cold_bytes += info.st_size   # charged only for work that produced rows
                self.remember_archive(path, parsed)
            add(parsed.newest_below(before_seq, want))
        return [taken[seq] for seq in sorted(taken, reverse=True)[:want]]
