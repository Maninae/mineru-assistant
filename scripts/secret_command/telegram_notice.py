"""Send one line for `/secret` to every surface that is on, and keep a names-only log of what happened.

- Sends through `lib.outbound.deliver`, marked sensitive: a notification never shows the text. Never
  `deliver-output.py --raw`: that also injects the text into the AI session, and the link message
  carries a live token.
- `SECRET_COMMAND_TELEGRAM_OUTBOX=<file>` (test seam) appends the message to that file instead of sending.
- The log (`$MINERU_HOME/logs/secret-command/command.log`, dir 0700, file 0600) records time, action,
  name and outcome. Never a value, a token, or a link.

Python 3.9-compatible. Stdlib only.
"""

import datetime
import os
import sys
from pathlib import Path

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from lib.outbound import OutboundMessage, TextFormat, deliver  # noqa: E402

OUTBOUND_SOURCE = "secret-command"
OUTBOX_ENV_VAR = "SECRET_COMMAND_TELEGRAM_OUTBOX"
LOG_DIR_MODE = 0o700
LOG_FILE_MODE = 0o600


def mineru_home() -> Path:
    return Path(os.environ.get("MINERU_HOME", str(Path.home() / ".mineru")))


def send_telegram_html(html_text: str) -> bool:
    """Send one HTML-formatted message; False when no surface delivered it."""
    outbox_path = os.environ.get(OUTBOX_ENV_VAR)
    if outbox_path:
        outbox_fd = os.open(outbox_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, LOG_FILE_MODE)
        os.fchmod(outbox_fd, LOG_FILE_MODE)  # it holds live links
        with os.fdopen(outbox_fd, "a", encoding="utf-8") as outbox_file:
            outbox_file.write(html_text + "\n---\n")
        return True
    try:
        message = OutboundMessage.from_text(html_text, OUTBOUND_SOURCE, TextFormat.HTML, sensitive=True)
        return deliver(message, mineru_home()).succeeded
    except Exception:  # noqa: BLE001 - its text could quote the link; run.sh sends the fallback alert
        return False


def append_log(action: str, name: str, outcome: str) -> None:
    """One tab-separated line; failures to log are swallowed (the message is what matters)."""
    try:
        log_dir = mineru_home() / "logs" / "secret-command"
        log_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(str(log_dir), LOG_DIR_MODE)
        log_path = log_dir / "command.log"
        log_fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, LOG_FILE_MODE)
        os.fchmod(log_fd, LOG_FILE_MODE)
        stamp = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
        with os.fdopen(log_fd, "a", encoding="utf-8") as log_file:
            log_file.write("%s\t%s\t%s\t%s\n" % (stamp, action, name or "-", outcome))
    except OSError:
        pass
