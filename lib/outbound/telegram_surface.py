"""The Telegram surface: formats, captions and time limits on top of `telegram_api`.

Captions: Telegram allows 1024 characters. A longer one is never cut short: the rest (plain text) or
the whole caption (markup, which cannot be split safely) follows as an ordinary message.

Python 3.9, stdlib only.
"""

import html
from pathlib import Path
from typing import Dict, NamedTuple, Optional

from lib.outbound.message import MediaKind, OutboundMessage, TextFormat
from lib.outbound.surface import DeliveryContext, Surface
from lib.outbound.telegram_api import TELEGRAM_CAPTION_LIMIT, post_photo, post_text, post_video
from lib.outbound.telegram_credentials import resolve_telegram_credentials
from lib.telegram_fmt import md_to_telegram_html

HTML_PARSE_MODE = "HTML"


class PhotoRequestStyle(NamedTuple):
    """How one sender's photo request differs from the default. The owner sees no difference."""

    upload_name: Optional[str] = None      # sent instead of the file's own name
    escape_plain_caption: bool = True      # False: the caption goes as written, with no parse mode


DEFAULT_PHOTO_STYLE = PhotoRequestStyle()
# These senders had their own request code; this keeps their requests byte-identical. New senders need no entry.
PHOTO_STYLE_BY_SOURCE: Dict[str, PhotoRequestStyle] = {
    "telegram-send-photo": PhotoRequestStyle(upload_name="collage.png"),
    "daily-exercise-suggestion": PhotoRequestStyle(upload_name="collage.png", escape_plain_caption=False),
}


class CaptionPlan(NamedTuple):
    """What rides with the media, and what follows it as a message."""

    caption: str
    parse_mode: Optional[str]
    follow_up: str = ""


def photo_style(message: OutboundMessage) -> PhotoRequestStyle:
    return PHOTO_STYLE_BY_SOURCE.get(message.source, DEFAULT_PHOTO_STYLE)


def plan_plain_photo_caption(caption: str) -> CaptionPlan:
    """Split first, then escape each part, so an entity like `&amp;` is never cut in half."""
    return CaptionPlan(html.escape(caption[:TELEGRAM_CAPTION_LIMIT]), HTML_PARSE_MODE,
                       html.escape(caption[TELEGRAM_CAPTION_LIMIT:]))


def plan_caption(message: OutboundMessage) -> CaptionPlan:
    """The caption for a photo or video message."""
    if not message.text:
        return CaptionPlan("", None)
    if message.text_format is TextFormat.PLAIN:
        if message.media_kind is MediaKind.PHOTO and photo_style(message).escape_plain_caption:
            return plan_plain_photo_caption(message.text)
        return CaptionPlan(message.text[:TELEGRAM_CAPTION_LIMIT], None, message.text[TELEGRAM_CAPTION_LIMIT:])
    markup = message.text if message.text_format is TextFormat.HTML else md_to_telegram_html(message.text)
    if len(markup) > TELEGRAM_CAPTION_LIMIT:
        return CaptionPlan("", HTML_PARSE_MODE, markup)
    return CaptionPlan(markup, HTML_PARSE_MODE)


class TelegramSurface(Surface):
    """Sends through the Bot API to the one allowlisted chat. Every accepted request buzzes the phone."""

    def note_phone_buzzed(self) -> None:
        self.phone_buzzed = True

    def check_available(self, workspace: Path) -> None:
        resolve_telegram_credentials()

    def first_wait_seconds(self, message: OutboundMessage) -> float:
        # Text: Keychain lookups plus one 30 s network timeout normally settle inside this.
        return {None: 35.0, MediaKind.PHOTO: 90.0, MediaKind.VIDEO: 200.0}[message.media_kind]

    def hard_limit_seconds(self, message: OutboundMessage) -> float:
        # Room for a 60 s rate-limit wait, and for a long brief's many chunks.
        return {None: 240.0, MediaKind.PHOTO: 240.0, MediaKind.VIDEO: 480.0}[message.media_kind]

    def deliver(self, message: OutboundMessage, context: DeliveryContext) -> None:
        credentials = resolve_telegram_credentials()
        if message.media_path is None:
            if message.text_format is TextFormat.PLAIN:
                post_text(credentials, message.text, None, self.note_phone_buzzed)
            elif message.text_format is TextFormat.HTML:
                post_text(credentials, message.text, HTML_PARSE_MODE, self.note_phone_buzzed)
            else:
                post_text(credentials, md_to_telegram_html(message.text), HTML_PARSE_MODE, self.note_phone_buzzed)
            return
        plan = plan_caption(message)
        if message.media_kind is MediaKind.PHOTO:
            post_photo(credentials, message.media_path, plan.caption, plan.parse_mode, photo_style(message).upload_name)
        else:
            post_video(credentials, message.media_path, plan.caption, plan.parse_mode)
        self.note_phone_buzzed()
        if plan.follow_up.strip():
            post_text(credentials, plan.follow_up, plan.parse_mode)
