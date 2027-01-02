"""`OutboundMessage`: one message to the owner, described without naming any surface.

Python 3.9, stdlib only.
"""

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional, Union


class TextFormat(str, Enum):
    """How `OutboundMessage.text` is written."""

    MARKDOWN = "markdown"
    HTML = "html"     # the small Telegram tag set (b, i, u, s, code, pre, a, blockquote)
    PLAIN = "plain"   # shown exactly as written; nothing in it becomes formatting


class MediaKind(str, Enum):
    """What `OutboundMessage.media_path` holds."""

    PHOTO = "photo"
    VIDEO = "video"


@dataclass(frozen=True)
class OutboundMessage:
    """One message: text, or a photo/video whose caption is `text`.

    - source: who is sending ("nightly-job", "raw", a brief's stem). Routing overrides match on it.
    - sensitive: no preview (a push, a lock screen) may show the text. The chat itself still does.
    - has_own_push: the sender fires its own notification, so no surface should add one.
    - The text never appears in `repr()`, so a traceback or a log line cannot leak it.
    """

    source: str
    text: str = field(default="", repr=False)
    text_format: TextFormat = TextFormat.MARKDOWN
    media_path: Optional[Path] = None
    media_kind: Optional[MediaKind] = None
    sensitive: bool = False
    has_own_push: bool = False

    def __post_init__(self) -> None:
        if not self.source:
            raise ValueError("an outbound message needs a source name")
        if (self.media_path is None) != (self.media_kind is None):
            raise ValueError("media_path and media_kind go together")
        if self.media_path is None and not self.text.strip():
            raise ValueError("an outbound message needs text or media")

    @classmethod
    def from_text(cls, text: str, source: str, text_format: TextFormat = TextFormat.MARKDOWN,
                  sensitive: bool = False, has_own_push: bool = False) -> "OutboundMessage":
        """A text message."""
        return cls(source=source, text=text, text_format=text_format, sensitive=sensitive, has_own_push=has_own_push)

    @classmethod
    def from_media(cls, media_path: Union[str, Path], media_kind: MediaKind, source: str, caption: Optional[str] = None,
                   caption_format: TextFormat = TextFormat.PLAIN, sensitive: bool = False,
                   has_own_push: bool = False) -> "OutboundMessage":
        """A photo or video; the caption is plain text unless the caller says otherwise."""
        return cls(source=source, text=caption or "", text_format=caption_format, media_path=Path(media_path),
                   media_kind=media_kind, sensitive=sensitive, has_own_push=has_own_push)
