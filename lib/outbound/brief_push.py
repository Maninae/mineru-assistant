"""The notification a delivered brief fires itself: title, teaser, and a link into the web app.

A message that uses this is sent with `has_own_push=True`, so the web chat does not add a second one.
Python 3.9, stdlib only.
"""

import os
import subprocess
import sys
from pathlib import Path

from lib.tldr import extract_title_and_tldr

PUSH_SEND_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "push_send.py"
PUSH_INTERPRETER = "/usr/bin/python3"
PUSH_SEND_TIMEOUT_SECONDS = 15   # a slow push service must not hold up the job
BRIEFS_DIR_PREFIX = "briefs_"


def fire_web_push_for_brief(brief_path: Path, content: str) -> None:
    """Run push_send.py for a brief. Never raises; a failure prints its class only.

    - The payload is a title, one line, and the app's `#brief/<feed>/<file>` link, never the brief.
    - A brief outside a `briefs_*` folder still notifies, without a link.
    - The tag is per feed, so a newer brief replaces the older notification on the device.
    - The whole environment is passed on: push_send.py picks its Keychain account and subscriber
      list from it, and a second install must use its own.
    """
    if not PUSH_SEND_SCRIPT.exists():
        return
    try:
        title, tldr = extract_title_and_tldr(content)
        title = title or brief_path.stem
        feed_folder = brief_path.parent.name
        argv = [PUSH_INTERPRETER, str(PUSH_SEND_SCRIPT), "--title", title, "--body", tldr or title,
                "--tag", f"mineru-{feed_folder}"]
        if feed_folder.startswith(BRIEFS_DIR_PREFIX):
            argv += ["--url", f"#brief/{feed_folder[len(BRIEFS_DIR_PREFIX):]}/{brief_path.name}"]
        subprocess.run(argv, timeout=PUSH_SEND_TIMEOUT_SECONDS, check=False, capture_output=True,
                       env={**os.environ})
    except Exception as push_error:
        print(f"push_send failed (non-fatal): {type(push_error).__name__}", file=sys.stderr)
