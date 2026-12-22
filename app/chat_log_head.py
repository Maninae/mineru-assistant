"""The chat log's head: its highest readable seq and the session's latest lock state.

One incremental `EventLogFollower` reads only bytes appended since the last call,
so `refresh()` is cheap enough for every request (send, events, the SSE hello)
and replaces full-file scans (`current_seq`) on those hot paths. The push
notifier's thread also calls `refresh()` each tick, so the head stays warm while
the gate is on.

Lock state (contract 13A) is the `meta.lock` of the latest event that carries
one (`"locked"` / `"unlocked"`; the daemon publishes it on `notice` and on the
UNLOCKED `bubble_final`), or None when the log has none (fresh log, or the last
lock event was archived away; the daemon republishes on its own start).

Python 3.9, stdlib only.
"""

import threading
from pathlib import Path
from typing import Dict, List, Optional

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
from lib import chat_event_log

LOCK_STATES = frozenset({"locked", "unlocked"})
FOLLOWER_BATCH_EVENTS = 500


def lock_state_of_event(event: Dict) -> Optional[str]:
    """The event's `meta.lock` when it is a known lock state, else None."""
    meta = event.get("meta")
    if not isinstance(meta, dict):
        return None
    lock = meta.get("lock")
    return lock if lock in LOCK_STATES else None


class ChatLogHead:
    """Thread-safe `last_seq` + `lock` for one chat dir (the first refresh reads the whole file)."""

    def __init__(self, chat_dir: Path) -> None:
        self.chat_dir = Path(chat_dir)
        self.follower = chat_event_log.EventLogFollower(self.chat_dir, 0)
        self.lock_state: Optional[str] = None
        self.lock = threading.Lock()

    def refresh(self) -> None:
        """Consume everything appended since the last call. Raises OSError on an unreadable log."""
        with self.lock:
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
