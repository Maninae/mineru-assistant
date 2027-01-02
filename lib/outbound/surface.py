"""The interface every surface implements, and the two errors it reports with.

Python 3.9, stdlib only.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from lib.outbound.message import OutboundMessage


class SurfaceFailed(Exception):
    """The message did not get through. The text is printed: no message text, no secrets."""


class SurfaceUnavailable(Exception):
    """This surface is not set up on this install. Same rule for the text.

    Set `quiet` when that is a normal way to run, so each send does not print a line about it.
    """

    def __init__(self, reason: str, quiet: bool = False) -> None:
        super().__init__(reason)
        self.quiet = quiet


@dataclass(frozen=True)
class DeliveryContext:
    """What a surface may need beyond the message.

    - workspace: the install root (`MINERU_HOME`).
    - already_pinged: the owner's phone already buzzed for this message.
    """

    workspace: Path
    already_pinged: bool = False


class Surface(ABC):
    """One place the owner reads messages. One subclass per module, one line in `registry.py`."""

    # Set to True by an adapter whose surface rings the phone by itself, as soon as any part of the
    # message arrived: a later part may still fail, and the phone has rung all the same.
    phone_buzzed = False

    @abstractmethod
    def check_available(self, workspace: Path) -> None:
        """Raise SurfaceUnavailable / SurfaceFailed when a send could not work. Sends nothing."""

    @abstractmethod
    def deliver(self, message: OutboundMessage, context: DeliveryContext) -> None:
        """Send the message; return only when it arrived.

        Raises SurfaceUnavailable, SurfaceFailed, or anything else (reported by class name only).
        Runs on its own thread, so it must not rely on signals or the working directory.
        """

    @abstractmethod
    def first_wait_seconds(self, message: OutboundMessage) -> float:
        """How long the next surface waits for this one before going ahead without it."""

    @abstractmethod
    def hard_limit_seconds(self, message: OutboundMessage) -> float:
        """When to give up on this surface, even if nothing else delivered."""
