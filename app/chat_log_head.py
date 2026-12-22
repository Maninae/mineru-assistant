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
A log truncated or rewritten IN PLACE (same inode, now shorter than what the
head last saw) always starts over too: the lock state is re-read from what the
file holds now, so a truncated log never keeps a stale `unlocked`.

Python 3.9, stdlib only.
"""

import os
import threading
from pathlib import Path
from typing import Dict, List, Optional

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
from lib import chat_event_log

LOCK_STATES = frozenset({"locked", "unlocked"})
FOLLOWER_BATCH_EVENTS = 500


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
        self.lock = threading.Lock()

    def start_over(self) -> None:
        """Caller holds the lock. Forget everything read so far; the next poll re-reads the whole file."""
        self.follower = chat_event_log.EventLogFollower(self.chat_dir, 0)
        self.lock_state = None
        self.log_size_seen = 0

    def restart_if_log_rolled_back(self) -> None:
        """Caller holds the lock. Start over on an in-place shrink, or on a new inode whose highest seq is below ours."""
        try:
            info = os.stat(self.chat_dir / chat_event_log.LOG_FILENAME)
            inode, size = info.st_ino, info.st_size
        except FileNotFoundError:
            inode, size = None, 0
        if inode == self.log_inode:
            if size < self.log_size_seen:
                self.start_over()
            self.log_size_seen = size
            return
        self.log_inode = inode
        self.log_size_seen = size
        if self.follower.last_seq and chat_event_log.current_seq(self.chat_dir) < self.follower.last_seq:
            self.start_over()
            self.log_size_seen = size

    def refresh(self) -> None:
        """Consume everything appended since the last call. Raises OSError on an unreadable log."""
        with self.lock:
            self.restart_if_log_rolled_back()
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
        """Refresh, then `{"last_seq", "lock"}`."""
        self.refresh()
        with self.lock:
            return {"last_seq": self.follower.last_seq, "lock": self.lock_state}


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
