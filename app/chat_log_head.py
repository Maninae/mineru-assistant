"""The chat log's head: its highest readable seq and the session's latest lock state.

One incremental `EventLogFollower` reads only bytes appended since the last call,
so `refresh()` is cheap enough for every request (send, events, the SSE hello)
and replaces full-file scans (`current_seq`) on those hot paths. The push
notifier's thread also calls `refresh()` each tick, so the head stays warm while
the gate is on.

Lock state (contract 13A) is the `meta.lock` of the latest event that carries
one (the daemon publishes it on `notice` and on the UNLOCKED `bubble_final`), or
None when the log has none. A present `meta.lock` that is not exactly the string
`"unlocked"` or `"locked"` counts as `"locked"` (fail closed).

If the log is replaced by one whose highest seq is below what was already read
(a reset, not an archive: archives keep seq monotonic), the head starts over.
A log truncated or rewritten IN PLACE (same inode) always starts over too: the
head remembers the file size it last saw, the first bytes of its first line
(`v`, `seq`, `ts` lead every line) and the bytes just before that size, so a
shorter file, a truncate-and-regrow past the old size, or a rewrite that keeps
line 1 is noticed. The lock state is then re-read from what the
file holds now, so a rewritten log never keeps a stale `unlocked`.

Python 3.9, stdlib only.
"""

import hashlib
import os
import threading
from pathlib import Path
from typing import Dict, List, Optional

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
from lib import chat_event_log

LOCK_STATES = frozenset({"locked", "unlocked"})
FOLLOWER_BATCH_EVENTS = 500
# Enough of line 1 to cover `{"v":1,"seq":N,"ts":T.ttt,`: a rewritten log has a different first line.
FIRST_LINE_FINGERPRINT_BYTES = 128
LOG_ID_HEX_CHARS = 16


def log_identity(inode: Optional[int], first_line: bytes) -> str:
    """A short id that changes when the log file is replaced or rewritten (new inode, or a different complete line 1).

    The client keeps chat on the device keyed by it (contract #22): a new id means its copy may not match.
    An empty log, or one whose first line is still partial, has no line 1 yet.
    """
    complete_line = first_line if first_line.endswith(b"\n") else b""
    material = b"%d:" % (inode if inode is not None else -1) + complete_line
    return hashlib.sha256(material).hexdigest()[:LOG_ID_HEX_CHARS]


def first_line_fingerprint(log_path: Path) -> bytes:
    """Line 1 up to its newline (at most FIRST_LINE_FINGERPRINT_BYTES); b"" for a missing or empty file."""
    try:
        with open(log_path, "rb") as handle:
            head = handle.read(FIRST_LINE_FINGERPRINT_BYTES)
    except FileNotFoundError:
        return b""
    return head.split(b"\n", 1)[0] + (b"\n" if b"\n" in head else b"")


def bytes_before(log_path: Path, end_offset: int) -> bytes:
    """The FIRST_LINE_FINGERPRINT_BYTES bytes ending at `end_offset` (b"" when unreadable)."""
    start = max(0, end_offset - FIRST_LINE_FINGERPRINT_BYTES)
    try:
        with open(log_path, "rb") as handle:
            handle.seek(start)
            return handle.read(end_offset - start)
    except FileNotFoundError:
        return b""


def lock_state_of_event(event: Dict) -> Optional[str]:
    """None when the event carries no `meta.lock`; its value when it is a known state; else "locked"."""
    meta = event.get("meta")
    if not isinstance(meta, dict) or "lock" not in meta:
        return None
    lock = meta["lock"]
    return lock if isinstance(lock, str) and lock in LOCK_STATES else "locked"


class ChatLogHead:
    """Thread-safe `last_seq` + `lock` for one chat dir (the first refresh reads the whole file)."""

    def __init__(self, chat_dir: Path) -> None:
        self.chat_dir = Path(chat_dir)
        self.follower = chat_event_log.EventLogFollower(self.chat_dir, 0)
        self.lock_state: Optional[str] = None
        self.log_inode: Optional[int] = None
        self.log_size_seen = 0
        self.first_line_seen = b""
        self.tail_seen = b""
        self.log_id = log_identity(None, b"")
        self.lock = threading.Lock()

    def start_over(self) -> None:
        """Caller holds the lock. Forget everything read so far; the next poll re-reads the whole file."""
        self.follower = chat_event_log.EventLogFollower(self.chat_dir, 0)
        self.lock_state = None
        self.log_size_seen = 0
        self.first_line_seen = b""
        self.tail_seen = b""

    def restart_if_log_rolled_back(self) -> None:
        """Caller holds the lock. Start over on an in-place rewrite (shrink or new line 1), or a new inode with a lower highest seq."""
        try:
            info = os.stat(self.chat_dir / chat_event_log.LOG_FILENAME)
            inode, size = info.st_ino, info.st_size
        except FileNotFoundError:
            inode, size = None, 0
        fingerprint = first_line_fingerprint(self.chat_dir / chat_event_log.LOG_FILENAME)
        if inode == self.log_inode:
            # A complete line 1 never changes in an append-only file; a partial one only grows.
            log_path = self.chat_dir / chat_event_log.LOG_FILENAME
            rewritten = (size < self.log_size_seen
                         or not fingerprint.startswith(self.first_line_seen) and self.first_line_seen != b""
                         or bytes_before(log_path, self.log_size_seen) != self.tail_seen)
            if rewritten:
                self.start_over()
            self.log_size_seen = size
            self.first_line_seen = fingerprint
            self.tail_seen = bytes_before(log_path, size)
            return
        self.first_line_seen = fingerprint
        self.log_inode = inode
        self.log_size_seen = size
        self.tail_seen = bytes_before(self.chat_dir / chat_event_log.LOG_FILENAME, size)
        if self.follower.last_seq and chat_event_log.current_seq(self.chat_dir) < self.follower.last_seq:
            self.start_over()
            self.log_size_seen = size
            self.first_line_seen = fingerprint
            self.tail_seen = bytes_before(self.chat_dir / chat_event_log.LOG_FILENAME, size)

    def refresh(self) -> None:
        """Consume everything appended since the last call. Raises OSError on an unreadable log."""
        with self.lock:
            self.restart_if_log_rolled_back()
            self.log_id = log_identity(self.log_inode, self.first_line_seen)
            while True:
                events: List[Dict] = self.follower.poll(FOLLOWER_BATCH_EVENTS)
                for event in events:
                    observed_lock = lock_state_of_event(event)
                    if observed_lock is not None:
                        self.lock_state = observed_lock
                if len(events) < FOLLOWER_BATCH_EVENTS:
                    return

    @property
    def last_seq(self) -> int:
        """Highest seq read so far (call `refresh()` first for "now")."""
        return self.follower.last_seq

    def snapshot(self) -> Dict:
        """Refresh, then `{"last_seq", "lock", "log_id"}`."""
        self.refresh()
        with self.lock:
            return {"last_seq": self.follower.last_seq, "lock": self.lock_state, "log_id": self.log_id}


HEADS: Dict[str, ChatLogHead] = {}
HEADS_LOCK = threading.Lock()


def head_for(chat_dir: Path) -> ChatLogHead:
    """The process-wide head for `chat_dir` (one per dir, created on first use)."""
    key = str(Path(chat_dir))
    with HEADS_LOCK:
        head = HEADS.get(key)
        if head is None:
            head = HEADS[key] = ChatLogHead(Path(chat_dir))
        return head
