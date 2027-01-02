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
    """One surface's result; `detail` is a short reason, never message text or a secret."""

    surface: str
    status: OutcomeStatus
    detail: str = ""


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

    def status_of(self, surface: str) -> Optional[OutcomeStatus]:
        """The surface's status, or None for a name that is not registered."""
        for outcome in self.outcomes:
            if outcome.surface == surface:
                return outcome.status
        return None
