"""In-memory presence: is the owner looking at the chat right now?

The chat view POSTs `{client_id, visible}` every 10 s while shown and once on
hide. The push notifier asks `is_owner_present()` at each turn end and pushes
only when no client reported `visible: true` within the window.

- Memory only: a restart forgets presence, which errs toward one extra push.
- Bounded: at most MAX_TRACKED_CLIENTS ids, the stalest evicted first.

Python 3.9, stdlib only.
"""

import threading
import time
from typing import Callable, Dict, Tuple

PRESENCE_WINDOW_SECONDS = 30.0
MAX_TRACKED_CLIENTS = 32


class ChatPresenceTracker:
    """Latest `(visible, reported_at)` per client id."""

    def __init__(self, clock: Callable[[], float] = time.monotonic,
                 window_seconds: float = PRESENCE_WINDOW_SECONDS) -> None:
        self.clock = clock
        self.window_seconds = window_seconds
        self.reports: Dict[str, Tuple[bool, float]] = {}
        self.lock = threading.Lock()

    def record(self, client_id: str, visible: bool) -> None:
        """Store one report; callers validate `client_id` first."""
        with self.lock:
            self.reports[client_id] = (bool(visible), self.clock())
            if len(self.reports) > MAX_TRACKED_CLIENTS:
                stalest = min(self.reports, key=lambda key: self.reports[key][1])
                del self.reports[stalest]

    def is_owner_present(self) -> bool:
        """True iff some client reported visible within the window."""
        with self.lock:
            now = self.clock()
            return any(
                visible and now - reported_at <= self.window_seconds
                for visible, reported_at in self.reports.values()
            )

    def clear(self) -> None:
        """Forget every report (tests)."""
        with self.lock:
            self.reports.clear()


# The one process-wide tracker the endpoint writes and the notifier reads.
PRESENCE = ChatPresenceTracker()
