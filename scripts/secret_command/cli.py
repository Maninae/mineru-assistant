"""Entry point behind Telegram `/secret` (Landline `custom_commands`, via run.sh). No AI turn.

    /secret               reply with the stored names (what `serve-secret.py --list` prints), no values
    /secret <name>        mint a one-time token and reply with a link to the web app's form
    anything else         one usage line

Landline passes the whole argument as ONE argv element (or none). Every path ends in exactly one Telegram
line; exit 0 means that line went out, 1 means it could not be sent (run.sh then sends a fallback alert).

- The link is `<webapp_base_url>/secret#<token>`: the token rides in the fragment, which the browser never
  sends to the server. It goes to the owner's chats only (Telegram, web chat),
  never into a log file or the AI session.
- Names follow the store-secret.sh rule and must contain a letter, so a value typed by mistake in the
  name's place (all digits and hyphens) is refused rather than turned into a Keychain item name.
- An invalid argument is never echoed back (it might be a value typed in the wrong place).

Python 3.9-compatible (runs under /usr/bin/python3). Stdlib only.
"""

import datetime
import html
import sys
from pathlib import Path
from typing import Dict, List

ENGINE_ROOT = Path(__file__).resolve().parents[2]
if str(ENGINE_ROOT) not in sys.path:
    sys.path.insert(0, str(ENGINE_ROOT))

from lib.secret_tokens import (  # noqa: E402
    BLOCK_REASON_STATE_UNREADABLE,
    TOKEN_TTL_SECONDS,
    SecretFormBlocked,
    SecretTokenStore,
    default_state_dir,
    is_valid_secret_name,
)
from lib.tailnet_devices import TailnetDeviceDirectory  # noqa: E402
from secret_command import keychain_names  # noqa: E402
from secret_command.base_url_config import BaseUrlConfigError, load_webapp_base_url  # noqa: E402
from secret_command.telegram_notice import append_log, mineru_home, send_telegram_html  # noqa: E402

FORM_PATH = "/secret"
USAGE_TEXT = (
    "🔐 /secret &lt;name&gt; sends you a one-time link to store a value under that name "
    "(lowercase letters, digits and hyphens, with at least one letter, e.g. /secret passport-number). "
    "/secret alone lists the stored names."
)


def has_letter(name: str) -> bool:
    return any("a" <= character <= "z" for character in name)


def clock_time(epoch_seconds: float) -> str:
    """Local HH:MM for block messages."""
    return datetime.datetime.fromtimestamp(epoch_seconds).strftime("%H:%M")


def describe_device(device_key: str) -> str:
    """'host-name (100.x.y.z)' when the tailnet knows the device, else the address; HTML-escaped."""
    label = TailnetDeviceDirectory().resolve(device_key).label
    return "%s (%s)" % (html.escape(label), html.escape(device_key)) if label else html.escape(device_key)


def build_link_message(name: str, link: str, replaces_existing: bool, blocked_devices: Dict[str, float]) -> str:
    """The Telegram text carrying the link. HTML parse mode; the name is [a-z0-9-] but escaped anyway."""
    minutes = TOKEN_TTL_SECONDS // 60
    # An explicit anchor, so the whole token is linked whatever Telegram's auto-linker does with a trailing - or _.
    escaped_link = html.escape(link, quote=True)
    lines = [
        "🔐 Store <b>%s</b>: open this link within %d minutes. It works once, and the value goes straight "
        "into the Keychain." % (html.escape(name), minutes),
        '<a href="%s">%s</a>' % (escaped_link, escaped_link),
    ]
    if replaces_existing:
        lines.append("Saving replaces the value already stored under %s." % html.escape(name))
    for device, blocked_until in sorted(blocked_devices.items()):
        lines.append("⛔ Device %s is blocked from the form until %s after bad link attempts; the link will not "
                     "open there before then." % (describe_device(device), clock_time(blocked_until)))
    return "\n".join(lines)


def build_list_message(names: List[str]) -> str:
    if not names:
        return "🔐 No secrets stored yet. Send /secret &lt;name&gt; to add one."
    return "🔐 Stored secrets: %s\nSend /secret &lt;name&gt; to add or replace one." % ", ".join(html.escape(name) for name in names)


def reply(html_text: str, action: str, name: str, outcome: str) -> int:
    """Send the one line and log the outcome; exit code 0 when sent, 1 when not."""
    sent = send_telegram_html(html_text)
    append_log(action, name, outcome if sent else outcome + ",send-failed")
    return 0 if sent else 1


def handle_list() -> int:
    try:
        names = keychain_names.list_secret_names()
    except Exception as list_error:  # noqa: BLE001 - one line to Telegram, whatever broke
        return reply("⚠️ /secret: could not list stored names (%s)." % type(list_error).__name__, "list", "", "error")
    return reply(build_list_message(names), "list", "", "listed:%d" % len(names))


def handle_mint(name: str) -> int:
    def fail(reason: str) -> int:
        return reply("⚠️ /secret %s: could not create a link (%s)." % (html.escape(name), html.escape(reason)), "mint", name, "error")

    try:
        base_url = load_webapp_base_url(mineru_home())
    except BaseUrlConfigError as config_error:
        return fail(str(config_error))
    try:
        replaces_existing = keychain_names.secret_exists(name)
    except Exception as lookup_error:  # noqa: BLE001
        return fail("Keychain lookup failed: %s" % type(lookup_error).__name__)
    token_store = SecretTokenStore(default_state_dir(mineru_home()))
    try:
        raw_token = token_store.mint(name, replaces_existing)
        blocked_devices = token_store.active_blocks().devices
    except SecretFormBlocked as blocked:
        # No link: it would only 404 until the block lifts.
        cause = ("because its token state file could not be read" if blocked.reason == BLOCK_REASON_STATE_UNREADABLE
                 else "after repeated bad link attempts")
        return reply("⛔ /secret %s: the form is blocked until %s %s. Send /secret %s again after that."
                     % (html.escape(name), clock_time(blocked.blocked_until), cause, html.escape(name)),
                     "mint", name, "blocked")
    except Exception as mint_error:  # noqa: BLE001 - a broken state dir is reported as such, never as a block
        return fail("token store error: %s" % type(mint_error).__name__)
    link = base_url + FORM_PATH + "#" + raw_token
    return reply(build_link_message(name, link, replaces_existing, blocked_devices), "mint", name, "link-sent")


def main(argv: List[str]) -> int:
    argument = argv[0].strip() if argv else ""
    if len(argv) > 1:
        return reply(USAGE_TEXT, "usage", "", "too-many-args")
    if not argument:
        return handle_list()
    if not is_valid_secret_name(argument) or not has_letter(argument):
        return reply(USAGE_TEXT, "usage", "", "invalid-name")
    return handle_mint(argument)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
