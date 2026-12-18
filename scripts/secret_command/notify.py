"""Telegram lines the web app triggers after the form is used (spawned detached by secret_store_endpoint).

    python3 -m secret_command.notify stored <name>    "🔐 Stored <name> in the Keychain."
    python3 -m secret_command.notify blocked <everyone|device-ip> <until-epoch> <reason> [device-name]   a block began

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

from lib.secret_tokens import (  # noqa: E402
    BAD_TOKEN_LIMIT,
    BAD_TOKEN_WINDOW_SECONDS,
    BLOCK_REASON_DEVICE,
    BLOCK_REASON_MANY_DEVICES,
    BLOCK_REASON_MANY_MISSES,
    BLOCK_REASON_STATE_UNREADABLE,
    BLOCK_REASON_UNKNOWN_SOURCE,
    GLOBAL_BAD_TOKEN_LIMIT,
    GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES,
    GLOBAL_BLOCK_SCOPE,
    is_valid_secret_name,
)
from secret_command.telegram_notice import append_log, send_telegram_html  # noqa: E402

CLEAR_COMMAND = "~/.mineru/scripts/secret_command/clear-blocks.sh"
WINDOW_MINUTES = BAD_TOKEN_WINDOW_SECONDS // 60
REASON_TEXT = {
    BLOCK_REASON_DEVICE: "after %d bad link attempts from it within %d minutes" % (BAD_TOKEN_LIMIT, WINDOW_MINUTES),
    BLOCK_REASON_UNKNOWN_SOURCE: "after %d bad link attempts within %d minutes from a source the web app cannot "
                                 "identify (something on this Mac, not through Tailscale)" % (BAD_TOKEN_LIMIT, WINDOW_MINUTES),
    BLOCK_REASON_MANY_DEVICES: "after %d devices were blocked for bad link attempts within %d minutes"
                               % (GLOBAL_BLOCK_AFTER_BLOCKED_DEVICES, WINDOW_MINUTES),
    BLOCK_REASON_MANY_MISSES: "after %d bad link attempts within %d minutes" % (GLOBAL_BAD_TOKEN_LIMIT, WINDOW_MINUTES),
    BLOCK_REASON_STATE_UNREADABLE: "because its token state file could not be read (open links were dropped)",
}
PROBING_TEXT = "If that was not you, something is probing the web app. "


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


def build_blocked_text(scope: str, blocked_until: float, reason: str, label: str = "") -> str:
    """Plain words: what is blocked, until when, why, and how to lift it early."""
    until = datetime.datetime.fromtimestamp(blocked_until).strftime("%H:%M")
    if scope == GLOBAL_BLOCK_SCOPE:
        probing = "" if reason == BLOCK_REASON_STATE_UNREADABLE else PROBING_TEXT
        return ("⛔ /secret is blocked until %s for everyone, %s. Every /secret link shows \"Link not valid\" "
                "until then, and /secret &lt;name&gt; will not hand out new links. %sTo lift it early: %s"
                % (until, REASON_TEXT[reason], probing, CLEAR_COMMAND))
    device = "%s (%s)" % (html.escape(label), html.escape(scope)) if label else html.escape(scope)
    return ("⛔ /secret: device %s is blocked until %s, %s. Links opened on that device show \"Link not valid\" "
            "until then; other devices still work. If that was not you, that device is probing the web app. To "
            "lift it early: %s" % (device, until, REASON_TEXT[reason], CLEAR_COMMAND))


def main(argv: List[str]) -> int:
    if len(argv) == 2 and argv[0] == "stored" and is_valid_secret_name(argv[1]):
        sent = send_telegram_html("🔐 Stored <b>%s</b> in the Keychain." % html.escape(argv[1]))
        append_log("stored", argv[1], "notified" if sent else "notify-failed")
        return 0 if sent else 1
    if len(argv) in (4, 5) and argv[0] == "blocked" and (argv[1] == GLOBAL_BLOCK_SCOPE or is_device_scope(argv[1])) \
            and argv[3] in REASON_TEXT:
        blocked_until = parse_blocked_until(argv[2])
        if blocked_until is None:
            return 2
        label = argv[4][:64] if len(argv) == 5 else ""
        sent = send_telegram_html(build_blocked_text(argv[1], blocked_until, argv[3], label))
        append_log("blocked", argv[1], "notified" if sent else "notify-failed")
        return 0 if sent else 1
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
