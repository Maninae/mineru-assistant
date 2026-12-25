"""Background retention for the web chat media store (app/CLAUDE.md contract #20, Retention).

One daemon thread, started by server.main only when the passphrase gate is on:
it runs `chat_media_store.sweep_media` at start and every 10 minutes. The rules
live in `lib/chat_media_sweep.py`. Logs carry counts only, and only when a pass
removed something or failed.

Python 3.9, stdlib only.
"""

import logging
import threading
import time
from pathlib import Path
from typing import Optional

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
from lib import chat_media_store

logger = logging.getLogger(__name__)

SWEEP_INTERVAL_SECONDS = 600.0


class MediaRetentionThread:
    """Calls the sweep on a fixed interval until stopped."""

    def __init__(self, chat_dir: Path, interval_seconds: float = SWEEP_INTERVAL_SECONDS) -> None:
        self.chat_dir = chat_dir
        self.interval_seconds = interval_seconds
        self.stop_event = threading.Event()
        self.thread: Optional[threading.Thread] = None

    def sweep_once(self) -> Optional[dict]:
        try:
            counts = chat_media_store.sweep_media(self.chat_dir, time.time())
        except Exception as sweep_error:
            logger.warning("chat media sweep failed (%s)", type(sweep_error).__name__)
            return None
        if counts.get("protection_lapsed"):
            # The daemon left spool files unread for over a day; their media is no longer kept past the budget.
            logger.warning("chat media sweep: %d sent items waited over 24 h for the daemon", counts["protection_lapsed"])
        if any(counts.values()):
            logger.info("chat media sweep: %s", " ".join("%s=%d" % item for item in sorted(counts.items())))
        return counts

    def run_forever(self) -> None:
        while not self.stop_event.is_set():
            self.sweep_once()
            self.stop_event.wait(self.interval_seconds)

    def start(self) -> None:
        self.thread = threading.Thread(target=self.run_forever, name="chat-media-retention", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=5)


def start_media_retention(chat_dir: Optional[Path]) -> Optional[MediaRetentionThread]:
    """server.main hook (gate on): start the sweeper, or None without a chat dir."""
    if chat_dir is None:
        return None
    retention = MediaRetentionThread(chat_dir)
    retention.start()
    return retention
