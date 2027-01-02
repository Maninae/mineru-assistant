"""Copy a message its sender already put on one surface to the other ones.

For the few senders that keep their own request on purpose: the daemon watchdog (a bug in this
package must not silence it) and `mineru telegram photo` (Telegram-only options). Everything else
calls `deliver`. Python 3.9, stdlib only.
"""

from pathlib import Path
from typing import List, Optional

from lib.outbound.dispatcher import deliver, load_routing_or_everything_on
from lib.outbound.message import OutboundMessage
from lib.outbound.registry import load_surface, surface_names
from lib.outbound.routing import workspace_root
from lib.outbound.surface import SurfaceUnavailable


def is_simply_not_set_up(name: str, workspace: Path) -> bool:
    """True when the surface says it is unused on this install, which is no failure of a copy."""
    try:
        load_surface(name).check_available(workspace)
    except SurfaceUnavailable as unavailable:
        return unavailable.quiet
    except Exception:   # a real problem: let the send report it
        return False
    return False


def copy_to_other_surfaces(message: OutboundMessage, already_on: str, already_pinged: bool,
                           workspace: Optional[Path] = None) -> bool:
    """Send `message` to every surface that is on, except `already_on`.

    Returns False when a copy was due and none arrived (the reason is on stderr).
    """
    root = workspace_root() if workspace is None else Path(workspace)
    routing = load_routing_or_everything_on(root)
    targets: List[str] = [name for name in surface_names()
                          if name != already_on and routing.is_on(name, message.source)
                          and not is_simply_not_set_up(name, root)]
    return not targets or deliver(message, root, surfaces=targets, already_pinged=already_pinged).succeeded
