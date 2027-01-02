"""One way out for every message to the owner: `deliver(message)` sends it to each surface that is on.

    from lib.outbound import OutboundMessage, TextFormat, deliver
    result = deliver(OutboundMessage.from_text("**Done**", source="my-job"))
    if not result.succeeded: ...

Architecture, rules and "how to add a surface": `lib/outbound/CLAUDE.md`. Python 3.9, stdlib only.
"""

from lib.outbound.dispatcher import deliver
from lib.outbound.message import MediaKind, OutboundMessage, TextFormat
from lib.outbound.result import DeliveryResult, OutcomeStatus, SurfaceOutcome

__all__ = ["DeliveryResult", "MediaKind", "OutboundMessage", "OutcomeStatus", "SurfaceOutcome", "TextFormat", "deliver"]
