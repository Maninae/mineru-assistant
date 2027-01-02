"""The Telegram-only functions older scripts still import through `scripts/deliver-output.py`.

They bypass routing and the web chat, so new code calls `lib.outbound.deliver` instead. Delete each
one when its last importer has moved (`grep -rn load_telegram_config`). Python 3.9, stdlib only.
"""

import html
import sys
from pathlib import Path
from typing import Callable, Optional, Tuple

from lib.outbound.surface import SurfaceFailed, SurfaceUnavailable
from lib.outbound.telegram_api import TELEGRAM_CAPTION_LIMIT, post_photo, post_text
from lib.outbound.telegram_credentials import TelegramCredentials, resolve_telegram_credentials


def load_telegram_config() -> Tuple[str, str]:
    """(token, chat id), or print the reason and exit 1."""
    try:
        credentials = resolve_telegram_credentials()
    except (SurfaceFailed, SurfaceUnavailable) as config_error:
        print(f"ERROR: {config_error}", file=sys.stderr)
        sys.exit(1)
    return credentials.token, credentials.chat_id


def succeeded(send: Callable[[], None]) -> bool:
    """Run a send; False plus one stderr line when it failed."""
    try:
        send()
    except SurfaceFailed as failed:
        print(f"Telegram: {failed}", file=sys.stderr)
        return False
    return True


def send_telegram(text: str, token: str, chat_id: str, parse_mode: Optional[str] = "HTML") -> bool:
    """Send text already in `parse_mode`, chunked. True when every chunk arrived."""
    return succeeded(lambda: post_text(TelegramCredentials(token, chat_id), text, parse_mode))


def send_telegram_photo(photo_path: str, caption: Optional[str], token: str, chat_id: str,
                        parse_mode: Optional[str] = "HTML") -> bool:
    """Send a photo; a caption past 1024 characters continues in a follow-up message.

    With parse_mode "HTML" the caption is plain text and is escaped here; with "" it goes as it is.
    """
    def prepared(part: str) -> str:
        return html.escape(part) if parse_mode and parse_mode.upper() == "HTML" else part

    def send() -> None:
        credentials, text = TelegramCredentials(token, chat_id), caption or ""
        post_photo(credentials, Path(photo_path), prepared(text[:TELEGRAM_CAPTION_LIMIT]), parse_mode)
        if text[TELEGRAM_CAPTION_LIMIT:]:
            post_text(credentials, prepared(text[TELEGRAM_CAPTION_LIMIT:]), parse_mode)

    return succeeded(send)
