"""Telegram lines the web app triggers after the form is used (spawned detached by secret_store_endpoint).

    python3 -m secret_command.notify stored <name>    "🔐 Stored <name> in the Keychain."
    python3 -m secret_command.notify blocked <everyone|device-ip> <until-epoch>   a bad-token block began

Runs as its own process so the web app never handles the Telegram bot token. argv carries a name at most.

Python 3.9-compatible. Stdlib only.
"""

import datetime
import html
import ipaddress
import math
import sys
from pathlib import Path
from typing import List

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from lib.secret_tokens import BAD_TOKEN_LIMIT, BAD_TOKEN_WINDOW_SECONDS, GLOBAL_BLOCK_SCOPE, is_valid_secret_name  # noqa: E402
from secret_command.telegram_notice import append_log, send_telegram_html  # noqa: E402

CLEAR_COMMAND = "~/.mineru/scripts/secret_command/clear-blocks.sh"


def parse_blocked_until(text: str):
    """Epoch seconds from argv, or None for anything that is not a finite number."""
    try:
        value = float(text)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def is_device_scope(scope: str) -> bool:
    try:
        ipaddress.ip_address(scope)
    except ValueError:
        return False
    return True


def build_blocked_text(scope: str, blocked_until: float) -> str:
    """Plain words: what is blocked, until when, and why a link looks dead meanwhile."""
    until = datetime.datetime.fromtimestamp(blocked_until).strftime("%H:%M")
    reason = "after %d bad link attempts within %d minutes" % (BAD_TOKEN_LIMIT, BAD_TOKEN_WINDOW_SECONDS // 60)
    if scope == GLOBAL_BLOCK_SCOPE:
        return ("⛔ /secret is blocked until %s %s: every /secret link shows \"Link not valid\" until then, "
                "and /secret &lt;name&gt; will not hand out new links. If that was not you, something that can "
                "reach the web app is probing it. To lift it early: %s" % (until, reason, CLEAR_COMMAND))
    return ("⛔ /secret: device %s is blocked until %s %s. Links opened on that device show \"Link not "
            "valid\" until then; other devices still work. If that was not you, that device is probing the "
            "web app. To lift it early: %s" % (html.escape(scope), until, reason, CLEAR_COMMAND))


def main(argv: List[str]) -> int:
    if len(argv) == 2 and argv[0] == "stored" and is_valid_secret_name(argv[1]):
        sent = send_telegram_html("🔐 Stored <b>%s</b> in the Keychain." % html.escape(argv[1]))
        append_log("stored", argv[1], "notified" if sent else "notify-failed")
        return 0 if sent else 1
    if len(argv) == 3 and argv[0] == "blocked" and (argv[1] == GLOBAL_BLOCK_SCOPE or is_device_scope(argv[1])):
        blocked_until = parse_blocked_until(argv[2])
        if blocked_until is None:
            return 2
        sent = send_telegram_html(build_blocked_text(argv[1], blocked_until))
        append_log("blocked", argv[1], "notified" if sent else "notify-failed")
        return 0 if sent else 1
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
