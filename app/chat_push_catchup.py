"""Announcement pushes the notifier owes from before it started (contract #19, Push).

A script's message can be written while the web app is down, above all right after a reboot, when
Telegram may be unreachable too. `meta.push` then asked for a push nobody was there to send.

- `<chat_dir>/push-notifier.json` (0600) holds the seq of the last announcement handled: pushed, tried,
  or skipped because the owner had the chat open. It is written after the attempt, so a crash in
  between repeats one push instead of losing it.
- On start, announcements after that seq with `meta.push` exactly true and at most MAX_AGE_SECONDS old
  are owed, the newest MAX_OWED of them.
- No usable state, or a log that started over (its last seq is below the saved one): only the age counts.

Python 3.9, stdlib only.
"""

import json
import logging
import os
import time
from pathlib import Path
from typing import Callable, Dict, List

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
from lib import chat_event_log

logger = logging.getLogger(__name__)

STATE_FILENAME = "push-notifier.json"
LAST_HANDLED_KEY = "last_handled_seq"
MAX_AGE_SECONDS = 30 * 60
MAX_OWED = 10
ANNOUNCEMENT_TYPES = ("delivery", "media")


def read_last_handled_seq(chat_dir: Path) -> int:
    """The saved seq, or 0 when there is none that can be used."""
    try:
        saved = json.loads((Path(chat_dir) / STATE_FILENAME).read_text(encoding="utf-8"))[LAST_HANDLED_KEY]
    except (OSError, ValueError, KeyError, TypeError):
        return 0
    return saved if type(saved) is int and saved > 0 else 0


def save_last_handled_seq(chat_dir: Path, seq: int) -> None:
    """Record `seq` atomically. A failure is logged and ignored: the worst case is one repeated push."""
    target = Path(chat_dir) / STATE_FILENAME
    temp = target.with_suffix(".tmp")
    try:
        fd = chat_event_log.open_private_file(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(json.dumps({LAST_HANDLED_KEY: seq}))
        os.replace(str(temp), str(target))
    except OSError as write_error:
        logger.warning("chat push: state not saved (%s)", type(write_error).__name__)


def asks_for_push(event: Dict) -> bool:
    """An announcement whose sender asked for a push. Events older than `meta.push` never are owed."""
    meta = event.get("meta")
    return (event.get("type") in ANNOUNCEMENT_TYPES and isinstance(event.get("seq"), int)
            and isinstance(meta, dict) and meta.get("push") is True)


def owed_announcements(chat_dir: Path, last_seq: int, now: Callable[[], float] = time.time) -> List[Dict]:
    """Announcements up to `last_seq` that still deserve their push, oldest first."""
    handled = read_last_handled_seq(chat_dir)
    if handled > last_seq:
        handled = 0
    oldest = now() - MAX_AGE_SECONDS
    owed = [event for event in chat_event_log.iter_log_events(Path(chat_dir) / chat_event_log.LOG_FILENAME)
            if handled < event["seq"] <= last_seq and asks_for_push(event)
            and isinstance(event.get("ts"), (int, float)) and event["ts"] >= oldest]
    return owed[-MAX_OWED:]
