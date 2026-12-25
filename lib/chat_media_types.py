"""Leaf types for the web chat media store: the rejection exception and the sniff result.

They live here (not in `lib/chat_media_store.py`, which re-exports them) so the photo and
voice sniffers can raise and return them without importing the store.

Python 3.9, stdlib only.
"""

from typing import Optional


class MediaRejected(Exception):
    """An upload or outbound file failed its checks; `reason` is a short machine string."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SniffResult:
    """What the bytes are. `source_format` is the input's format (photos may still need conversion).

    `needs_resize`: a photo whose long edge is over the stored cap; sips converts it with `-Z`.
    """

    __slots__ = ("kind", "mime", "ext", "source_format", "duration_s", "width", "height", "name", "needs_resize")

    def __init__(self, kind: str, mime: str, ext: str, source_format: str, duration_s: Optional[float] = None,
                 width: Optional[int] = None, height: Optional[int] = None, name: Optional[str] = None,
                 needs_resize: bool = False) -> None:
        self.kind, self.mime, self.ext, self.source_format = kind, mime, ext, source_format
        self.duration_s, self.width, self.height, self.name = duration_s, width, height, name
        self.needs_resize = needs_resize

    @property
    def needs_conversion(self) -> bool:
        return self.kind == "photo" and (self.source_format != "jpeg" or self.needs_resize)
