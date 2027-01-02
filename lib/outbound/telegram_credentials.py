"""Telegram token, chat id and allowlist: Keychain first, environment second, fail-closed.

- The allowlist is the one the chat daemon's guard reads: comma-separated chat ids; missing or empty
  blocks every send. The daemon's package is not imported, so a bug there cannot stop deliveries.
- The Keychain account is `MINERU_KEYCHAIN_ACCOUNT`, so a second install uses its own bot.

Python 3.9, stdlib only.
"""

import os
import subprocess
from typing import List, NamedTuple, Optional

from lib.keychain_account import resolve_keychain_account
from lib.outbound.surface import SurfaceFailed, SurfaceUnavailable

KEYCHAIN_LOOKUP_TIMEOUT_SECONDS = 5
TOKEN_SERVICE = "telegram-bot-token"
CHAT_ID_SERVICE = "telegram-chat-id"
ALLOWLIST_SERVICE = "telegram-allowed-chat-ids"
TOKEN_ENV_VAR = "TELEGRAM_BOT_TOKEN"
CHAT_ID_ENV_VAR = "TELEGRAM_CHAT_ID"


class TelegramCredentials(NamedTuple):
    """An allowlisted destination. `repr` hides the token."""

    token: str
    chat_id: str

    def __repr__(self) -> str:
        return "TelegramCredentials(<hidden>)"


def keychain_get(service: str, account: Optional[str] = None) -> Optional[str]:
    """Read a secret from the macOS Keychain; None when it is missing or the lookup fails."""
    try:
        completed = subprocess.run(
            ["security", "find-generic-password", "-a", account or resolve_keychain_account("outbound"),
             "-s", service, "-w"],
            capture_output=True, text=True, timeout=KEYCHAIN_LOOKUP_TIMEOUT_SECONDS,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return completed.stdout.strip() if completed.returncode == 0 else None


def allowlisted_chat_ids(raw_allowlist: Optional[str]) -> List[str]:
    return [chat_id.strip() for chat_id in (raw_allowlist or "").split(",") if chat_id.strip()]


def resolve_telegram_credentials() -> TelegramCredentials:
    """The bot token and allowlisted chat id.

    Raises:
        SurfaceUnavailable: no token or chat id anywhere.
        SurfaceFailed: the allowlist is missing, or does not contain the chat id.
    """
    account = resolve_keychain_account("outbound")
    token = keychain_get(TOKEN_SERVICE, account) or os.environ.get(TOKEN_ENV_VAR)
    chat_id = keychain_get(CHAT_ID_SERVICE, account) or os.environ.get(CHAT_ID_ENV_VAR)
    if not token or not chat_id:
        missing = [name for name, value in ((TOKEN_SERVICE, token), (CHAT_ID_SERVICE, chat_id)) if not value]
        raise SurfaceUnavailable(f"no {' or '.join(missing)} in Keychain (account {account})")
    allowlist = allowlisted_chat_ids(keychain_get(ALLOWLIST_SERVICE, account))
    if not allowlist:
        raise SurfaceFailed(f"{ALLOWLIST_SERVICE} not set in Keychain, blocking delivery")
    if chat_id not in allowlist:
        raise SurfaceFailed("the chat id is not in the Telegram allowlist")
    return TelegramCredentials(token, chat_id)
