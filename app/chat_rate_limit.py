"""Sliding-window rate limiter for the chat routes.

Global (one owner, one passphrase; tailnet addresses are not identities), in
memory (a restart resetting the window is harmless: the limits only cap a
runaway client loop, the passphrase gate is the real wall).

Python 3.9, stdlib only.
"""

import collections
import math
import threading
import time
from typing import Callable, Deque, Optional


class SlidingWindowRateLimiter:
    """At most `max_events` acquisitions in any `window_seconds` span."""

    def __init__(self, max_events: int, window_seconds: float,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.max_events = max_events
        self.window_seconds = window_seconds
        self.clock = clock
        self.recent_event_times: Deque[float] = collections.deque()
        self.lock = threading.Lock()

    def try_acquire(self) -> Optional[int]:
        """Record one event and return None, or return Retry-After seconds when over the limit."""
        with self.lock:
            now = self.clock()
            while self.recent_event_times and now - self.recent_event_times[0] >= self.window_seconds:
                self.recent_event_times.popleft()
            if len(self.recent_event_times) >= self.max_events:
                wait = self.window_seconds - (now - self.recent_event_times[0])
                return max(1, int(math.ceil(wait)))
            self.recent_event_times.append(now)
            return None

    def reset(self) -> None:
        """Forget every recorded event (tests)."""
        with self.lock:
            self.recent_event_times.clear()
