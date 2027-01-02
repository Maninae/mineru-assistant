"""The doctor's two outputs: one line to the operator, one inject file to the main session.

Python 3.9 compatible.

- The line goes through the workspace's `scripts/deliver-output.py --raw`, to every surface that is on
  (Telegram, web chat). It counts as sent when one of them took it. The doctor has no other way to
  reach anyone.
- The inject file is the chat daemon's ordinary queue format (`<YYYYMMDDTHHMMSS>-<label>.json`
  with `label` and `content`) plus `"dispatch_now": true`, which asks the daemon to start a turn
  by itself. A daemon that does not know the key ignores it and prepends the report to the next
  message instead. The file is renamed into place, so the daemon never reads half of it.
"""

import datetime as dt
import json
import logging
import time
from pathlib import Path
from typing import Callable, List

from health_watchdog.subprocess_deadline import CommandOutcome, run_with_deadline
from recovery_doctor.files import write_text_atomic
from recovery_doctor.settings import DELIVER_DEADLINE_SECONDS, Settings

logger = logging.getLogger("recovery_doctor")

PYTHON_BIN = "/usr/bin/python3"
OUTBOUND_SOURCE = "recovery-doctor"
INJECT_STEM_FORMAT = "%Y%m%dT%H%M%S"
INJECT_LABEL = "recovery-report"
TELEGRAM_ATTEMPTS = 3
TELEGRAM_RETRY_SECONDS = 20


def send_telegram_line(
    settings: Settings, text: str, run: Callable[[List[str], float], CommandOutcome] = run_with_deadline,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Send the one line. Retries only a clean failure: after a timeout it may have gone out already."""
    argv = [PYTHON_BIN, str(settings.home / "scripts" / "deliver-output.py"), "--source", OUTBOUND_SOURCE, "--raw", text]
    for attempt in range(TELEGRAM_ATTEMPTS):
        outcome = run(argv, DELIVER_DEADLINE_SECONDS)
        if outcome.succeeded:
            return True
        logger.error("telegram attempt %d: %s rc=%s", attempt + 1, outcome.status, outcome.returncode)
        if outcome.status == "timeout":
            return False
        if attempt < TELEGRAM_ATTEMPTS - 1:
            sleep(TELEGRAM_RETRY_SECONDS)
    return False


def write_inject_file(settings: Settings, content: str, now: dt.datetime, dispatch_now: bool) -> Path:
    """Queue `content` for the main session; returns the file."""
    payload = {"label": INJECT_LABEL, "content": content}
    if dispatch_now:
        payload["dispatch_now"] = True  # type: ignore[assignment]
    path = settings.inject_queue_dir / ("%s-%s.json" % (now.strftime(INJECT_STEM_FORMAT), INJECT_LABEL))
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False))
    return path
