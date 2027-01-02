"""The doctor's two outputs: one line to the operator, one inject file to the main session.

Python 3.9 compatible.

- The line goes through the workspace's `scripts/deliver-output.py --raw`, to every surface that is on
  (Telegram, web chat). It counts as sent when one of them took it. When only the web chat did, the
  line is repeated on Telegram alone: after an outage the web app may not be up to push, and the
  doctor has no other way to ring the phone.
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
# deliver-output.py prints this after exit 0, followed by the surfaces to try again.
PHONE_NOT_PINGED_PREFIX = "Phone not pinged: "


def surface_to_repeat_on(deliver_stdout: str) -> str:
    """The surface that failed to ring the phone, or "" when the phone was served."""
    for line in deliver_stdout.splitlines():
        if line.startswith(PHONE_NOT_PINGED_PREFIX):
            return line[len(PHONE_NOT_PINGED_PREFIX):].split()[0]
    return ""


def send_telegram_line(
    settings: Settings, text: str, run: Callable[[List[str], float], CommandOutcome] = run_with_deadline,
    sleep: Callable[[float], None] = time.sleep,
) -> bool:
    """Send the one line; True when it arrived somewhere.

    - Retries a clean failure: after a timeout it may have gone out already.
    - Once one surface has it, further attempts go only to the one that should have rung the phone.
    """
    deliver_script = str(settings.home / "scripts" / "deliver-output.py")
    repeat_on, arrived = "", False
    for attempt in range(TELEGRAM_ATTEMPTS):
        only_there = ["--again-on", repeat_on] if repeat_on else []
        outcome = run([PYTHON_BIN, deliver_script, "--source", OUTBOUND_SOURCE, *only_there, "--raw", text],
                      DELIVER_DEADLINE_SECONDS)
        if outcome.succeeded:
            arrived = True
            repeat_on = surface_to_repeat_on(outcome.stdout)
            if not repeat_on:
                return True
            logger.warning("attempt %d: arrived, but %s did not ring the phone", attempt + 1, repeat_on)
        else:
            logger.error("telegram attempt %d: %s rc=%s", attempt + 1, outcome.status, outcome.returncode)
            if outcome.status == "timeout":
                return arrived
        if attempt < TELEGRAM_ATTEMPTS - 1:
            sleep(TELEGRAM_RETRY_SECONDS)
    return arrived


def write_inject_file(settings: Settings, content: str, now: dt.datetime, dispatch_now: bool) -> Path:
    """Queue `content` for the main session; returns the file."""
    payload = {"label": INJECT_LABEL, "content": content}
    if dispatch_now:
        payload["dispatch_now"] = True  # type: ignore[assignment]
    path = settings.inject_queue_dir / ("%s-%s.json" % (now.strftime(INJECT_STEM_FORMAT), INJECT_LABEL))
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False))
    return path
