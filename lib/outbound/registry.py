"""Which surfaces exist, and the order they are tried in.

- Adding a surface is one new module plus one line here.
- Order matters: a surface that buzzes the phone by itself goes before one that has to be told
  whether to push.
- Modules are imported on first use, inside that surface's own attempt: a broken dependency of one
  adapter (the Markdown converter lives in the chat daemon's repo) must not silence the others.

Python 3.9, stdlib only.
"""

import importlib
from typing import Dict, NamedTuple, Tuple

from lib.outbound.surface import Surface


class SurfaceLocation(NamedTuple):
    """How a surface is named in a sentence ("delivered via ..."), and where its adapter lives."""

    label: str
    module: str
    class_name: str


SURFACE_LOCATIONS: Dict[str, SurfaceLocation] = {
    "telegram": SurfaceLocation("Telegram", "lib.outbound.telegram_surface", "TelegramSurface"),
    "webchat": SurfaceLocation("the web chat", "lib.outbound.webchat_surface", "WebchatSurface"),
}


def surface_names() -> Tuple[str, ...]:
    """Every registered name, in the order they are tried."""
    return tuple(SURFACE_LOCATIONS)


def surface_label(name: str) -> str:
    return SURFACE_LOCATIONS[name].label


def load_surface(name: str) -> Surface:
    """Import and build one surface. Raises KeyError for an unknown name, or whatever its import raises."""
    location = SURFACE_LOCATIONS[name]
    return getattr(importlib.import_module(location.module), location.class_name)()
