"""Telegram lines the web app triggers after the form is used (spawned detached by secret_store_endpoint).

    python3 -m secret_command.notify stored <name>    "🔐 Stored <name> in the Keychain."
    python3 -m secret_command.notify lockout          bad-token limit hit; every open link was cancelled

Runs as its own process so the web app never handles the Telegram bot token. argv carries a name at most.

Python 3.9-compatible. Stdlib only.
"""

import html
import sys
from pathlib import Path
from typing import List

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from lib.secret_tokens import BAD_TOKEN_LIMIT, BAD_TOKEN_WINDOW_SECONDS, is_valid_secret_name  # noqa: E402
from secret_command.telegram_notice import append_log, send_telegram_html  # noqa: E402

LOCKOUT_TEXT = (
    "⚠️ /secret: %d bad link attempts within %d minutes, so every open /secret link was cancelled and new "
    "ones are refused for a while. If that was not you, something on the tailnet is probing the web app."
    % (BAD_TOKEN_LIMIT, BAD_TOKEN_WINDOW_SECONDS // 60)
)


def main(argv: List[str]) -> int:
    if len(argv) == 2 and argv[0] == "stored" and is_valid_secret_name(argv[1]):
        sent = send_telegram_html("🔐 Stored <b>%s</b> in the Keychain." % html.escape(argv[1]))
        append_log("stored", argv[1], "notified" if sent else "notify-failed")
        return 0 if sent else 1
    if argv == ["lockout"]:
        sent = send_telegram_html(LOCKOUT_TEXT)
        append_log("lockout", "", "notified" if sent else "notify-failed")
        return 0 if sent else 1
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
