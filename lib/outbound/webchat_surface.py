"""The web chat surface: appends the message to the chat's event log (`lib/chat_event_log.py`).

Text becomes one `delivery` event; a photo or video becomes one `media` event through
`lib/chat_media_store.store_outbound_media`. Both have origin "delivery" and no turn id, and
carry these `meta` keys (media events add them to their media fields):

    source     str   who sent it ("raw", a brief's stem, ...)
    push       bool  the web app should notify: nothing buzzed the phone yet, and the sender
                     fires no notification of its own
    sensitive  true  only when set: a notification must not show the text

`body` is always Markdown; HTML and plain input are converted so they look the same.
On when `<workspace>/landline.json` lists "webchat" in `transports` and names an existing private
`webchat.state_dir`, which is never created here. Python 3.9, stdlib only.

That workspace must belong to the sender's Keychain account (`keychain_account` in landline.json):
Telegram picks its recipient by account, the web chat by folder, and a job of a second install that
lost its `MINERU_HOME` must not put a private message into the first install's chat.
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from lib import chat_event_log, chat_media_store
from lib.keychain_account import DEFAULT_KEYCHAIN_ACCOUNT, resolve_keychain_account
from lib.outbound.html_to_markdown import html_to_markdown
from lib.outbound.markdown_text import escape_markdown, escape_raw_html_tags
from lib.outbound.message import OutboundMessage, TextFormat
from lib.outbound.surface import DeliveryContext, Surface, SurfaceUnavailable

LANDLINE_CONFIG_FILENAME = "landline.json"
WEBCHAT_TRANSPORT_NAME = "webchat"
DELIVERY_EVENT_TYPE = "delivery"
DELIVERY_ORIGIN = "delivery"
# Keeps one event line under the log's own 512 KiB cap even for 4-byte characters.
MAX_BODY_CHARS = 100_000
TRUNCATION_NOTE = "\n\n*(cut here: the message was too long for the chat)*"


def resolve_webchat_dir(workspace: Path) -> Optional[Path]:
    """The chat dir when `<workspace>/landline.json` enables web chat, else None.

    Raises SurfaceUnavailable when the workspace belongs to another Keychain account, and
    OSError / ValueError / PermissionError for an unreadable config or an unsafe directory.
    """
    config_path = Path(workspace) / LANDLINE_CONFIG_FILENAME
    if not config_path.is_file():
        return None
    config = json.loads(config_path.read_text(encoding="utf-8"))
    transports = config.get("transports") if isinstance(config, dict) else None
    if not isinstance(transports, list) or WEBCHAT_TRANSPORT_NAME not in transports:
        return None
    webchat = config.get("webchat")
    state_dir = webchat.get("state_dir") if isinstance(webchat, dict) else None
    if not isinstance(state_dir, str) or not os.path.isabs(state_dir):
        return None
    if (config.get("keychain_account") or DEFAULT_KEYCHAIN_ACCOUNT) != resolve_keychain_account("outbound"):
        raise SurfaceUnavailable("this workspace belongs to another Keychain account (check MINERU_HOME)")
    chat_dir = Path(state_dir)
    if not chat_dir.exists() and not chat_dir.is_symlink():
        raise FileNotFoundError("web chat dir does not exist")
    return chat_event_log.ensure_chat_dir(chat_dir)   # refuses a symlink, foreign owner, loose mode


def text_as_markdown(message: OutboundMessage) -> str:
    """The message text (or caption) as the Markdown the web chat renders."""
    if message.text_format is TextFormat.HTML:
        return html_to_markdown(message.text)
    if message.text_format is TextFormat.PLAIN:
        return escape_markdown(message.text)
    return escape_raw_html_tags(message.text)


def delivery_meta(message: OutboundMessage, context: DeliveryContext) -> Dict[str, Any]:
    """The meta keys in the module docstring."""
    meta: Dict[str, Any] = {
        "source": message.source,
        "push": not context.already_pinged and not message.has_own_push,
    }
    if message.sensitive:
        meta["sensitive"] = True
    return meta


class WebchatSurface(Surface):
    """Writes to the local event log. The web app decides about notifications from `meta`."""

    def check_available(self, workspace: Path) -> None:
        self.chat_dir_or_unavailable(workspace)

    def chat_dir_or_unavailable(self, workspace: Path) -> Path:
        chat_dir = resolve_webchat_dir(workspace)
        if chat_dir is None:
            raise SurfaceUnavailable("web chat is not enabled in landline.json", quiet=True)
        return chat_dir

    def first_wait_seconds(self, message: OutboundMessage) -> float:
        return self.hard_limit_seconds(message)

    def hard_limit_seconds(self, message: OutboundMessage) -> float:
        # Text waits at most 2 s for the log's lock; media may convert an oversized photo (30 s).
        return 10.0 if message.media_path is None else 75.0

    def deliver(self, message: OutboundMessage, context: DeliveryContext) -> None:
        chat_dir = self.chat_dir_or_unavailable(context.workspace)
        body, meta = text_as_markdown(message), delivery_meta(message, context)
        if message.media_path is not None:
            # The store refuses a link itself; what the link leads to is checked like any other file.
            media_file = Path(os.path.realpath(str(message.media_path)))
            chat_media_store.store_outbound_media(chat_dir, media_file, body, extra_meta=meta)
            return
        if len(body) > MAX_BODY_CHARS:
            body = body[:MAX_BODY_CHARS] + TRUNCATION_NOTE
        chat_event_log.append_event(chat_dir, DELIVERY_EVENT_TYPE, DELIVERY_ORIGIN, body=body, meta=meta)
