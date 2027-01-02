"""What happened to one message: an outcome per surface, and the overall verdict.

Python 3.9, stdlib only.
"""

from dataclasses import dataclass
from enum import Enum
from typing import List, Optional


class OutcomeStatus(str, Enum):
    """The four ways a surface can end."""

    DELIVERED = "delivered"
    FAILED = "failed"             # it was on and set up, and the message did not get through
    OFF = "off"                   # the owner turned it off: not tried, not a failure
    UNAVAILABLE = "unavailable"   # it is on but not set up on this install


@dataclass(frozen=True)
class SurfaceOutcome:
    """One surface's result.

    - detail: a short reason, never message text or a secret.
    - phone_buzzed: the surface rang the phone by itself, even when a later part of the message failed.
    - quiet: unavailable because this install does not use the surface, which is normal.
    """

    surface: str
    status: OutcomeStatus
    detail: str = ""
    phone_buzzed: bool = False
    quiet: bool = False


@dataclass(frozen=True)
class DeliveryResult:
    """Outcomes in the order the surfaces were tried."""

    outcomes: List[SurfaceOutcome]

    @property
    def succeeded(self) -> bool:
        """True when at least one surface delivered (a retry would then send a duplicate)."""
        return bool(self.delivered_surfaces)

    @property
    def delivered_surfaces(self) -> List[str]:
        return [outcome.surface for outcome in self.outcomes if outcome.status is OutcomeStatus.DELIVERED]

    @property
    def surfaces_to_retry_for_a_ping(self) -> List[str]:
        """The surfaces that should have rung, when the message arrived somewhere but no phone rang by itself.

        The web chat only asks the web app for a push, which needs that app and the network. An urgent
        sender should not count on it: it repeats the message on these surfaces, or alerts another way. A surface that is on but cannot be set up counts: an unreadable Keychain looks the
        same as a missing item, and the web app's push needs the Keychain too.
        """
        if not self.succeeded or any(outcome.phone_buzzed for outcome in self.outcomes):
            return []
        return [outcome.surface for outcome in self.outcomes
                if outcome.status is OutcomeStatus.FAILED
                or (outcome.status is OutcomeStatus.UNAVAILABLE and not outcome.quiet)]

    def status_of(self, surface: str) -> Optional[OutcomeStatus]:
        """The surface's status, or None for a name that is not registered."""
        for outcome in self.outcomes:
            if outcome.surface == surface:
                return outcome.status
        return None
