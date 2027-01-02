"""`deliver(message)`: try every surface that is on, and report one outcome each.

- Each surface runs on its own daemon thread, so one that raises, exits or hangs never stops another.
- They are tried in registry order. The next one starts when the previous one settled, or after its
  first wait: whether the web chat should push depends on whether Telegram already buzzed.
- A surface still running then gets more time only while nothing else delivered. Once something did,
  `deliver` returns by RETURN_BY_SECONDS, which fits the 60 s deadline of the callers that kill a
  slow send (health watchdog, recovery doctor).
- A surface that rang the phone and then failed (a later chunk was refused) still counts as the one ping.
- One stderr line per failed surface: a class name or a short reason, never text or secrets.

Python 3.9, stdlib only.
"""

import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from lib.outbound.message import MediaKind, OutboundMessage
from lib.outbound.registry import load_surface, surface_names
from lib.outbound.result import DeliveryResult, OutcomeStatus, SurfaceOutcome
from lib.outbound.routing import Routing, RoutingConfigError, read_routing, workspace_root
from lib.outbound.surface import DeliveryContext, Surface, SurfaceFailed, SurfaceUnavailable

RETURN_BY_SECONDS: Dict[Optional[MediaKind], float] = {
    None: 50.0,
    MediaKind.PHOTO: 120.0,
    MediaKind.VIDEO: 240.0,
}
STRAGGLER_POLL_SECONDS = 0.1


class SurfaceAttempt:
    """One surface's send, running on its own thread."""

    def __init__(self, name: str, surface: Surface, message: OutboundMessage, context: DeliveryContext) -> None:
        self.name = name
        self.surface = surface
        self.started = time.monotonic()
        self.hard_limit = surface.hard_limit_seconds(message)
        self.outcome: Optional[SurfaceOutcome] = None
        self.quiet = False
        self.settled = threading.Event()
        self.thread = threading.Thread(target=self.run, args=(message, context), name=f"outbound-{name}", daemon=True)
        self.thread.start()

    def run(self, message: OutboundMessage, context: DeliveryContext) -> None:
        """Thread body: turn whatever happens into an outcome."""
        status, detail = OutcomeStatus.DELIVERED, ""
        try:
            self.surface.deliver(message, context)
        except SurfaceUnavailable as unavailable:
            status, detail, self.quiet = OutcomeStatus.UNAVAILABLE, str(unavailable), unavailable.quiet
        except SurfaceFailed as failed:
            status, detail = OutcomeStatus.FAILED, str(failed)
        except BaseException as unexpected:   # SystemExit included: a surface must not end the process
            status, detail = OutcomeStatus.FAILED, type(unexpected).__name__
        self.outcome = SurfaceOutcome(self.name, status, detail, self.surface.phone_buzzed)
        self.settled.set()

    @property
    def delivered(self) -> bool:
        return self.outcome is not None and self.outcome.status is OutcomeStatus.DELIVERED

    def outcome_or_timeout(self) -> SurfaceOutcome:
        """The outcome, or a failure naming how long we waited."""
        waited = time.monotonic() - self.started
        return self.outcome or SurfaceOutcome(self.name, OutcomeStatus.FAILED, f"no answer after {waited:.0f} s",
                                              self.surface.phone_buzzed)


def load_routing_or_everything_on(workspace: Path) -> Routing:
    """The owner's switches; an unusable file means every surface on, said loudly."""
    try:
        routing = read_routing(workspace)
    except RoutingConfigError as config_error:
        print(f"WARNING: config/outbound.json ignored, every surface is ON: {config_error}", file=sys.stderr)
        return Routing()
    except Exception as unexpected:   # whatever it is, it must not cost the owner an alert
        print(f"WARNING: config/outbound.json ignored, every surface is ON: {type(unexpected).__name__}", file=sys.stderr)
        return Routing()
    for name in routing.unknown_surfaces():
        print(f"WARNING: config/outbound.json names an unknown surface {name!r}", file=sys.stderr)
    return routing


def wait_for_stragglers(attempts: List[SurfaceAttempt], return_by: float) -> None:
    """Give unsettled surfaces their time: up to the hard limit, or `return_by` once something delivered."""
    while True:
        something_delivered = any(attempt.delivered for attempt in attempts)
        now = time.monotonic()
        waiting = [attempt for attempt in attempts if not attempt.settled.is_set()
                   and now < attempt.started + attempt.hard_limit
                   and not (something_delivered and now >= return_by)]
        if not waiting:
            return
        waiting[0].settled.wait(STRAGGLER_POLL_SECONDS)


def report_failures(result: DeliveryResult, quiet_surfaces: List[str], source: str) -> None:
    """One stderr line per surface that should have delivered, and a plain verdict when nothing did."""
    for outcome in result.outcomes:
        if outcome.status is OutcomeStatus.FAILED:
            print(f"outbound: {outcome.surface} failed: {outcome.detail}", file=sys.stderr)
        elif outcome.status is OutcomeStatus.UNAVAILABLE and outcome.surface not in quiet_surfaces:
            print(f"outbound: {outcome.surface} unavailable: {outcome.detail}", file=sys.stderr)
    if result.succeeded:
        return
    if all(outcome.status is OutcomeStatus.OFF for outcome in result.outcomes):
        reason = "every surface is turned off (see `outbound status`)"
    else:
        reason = "no surface delivered it"
    print(f"ERROR: message from {source!r} was not sent: {reason}", file=sys.stderr)


def deliver(message: OutboundMessage, workspace: Optional[Path] = None, surfaces: Optional[Sequence[str]] = None,
            already_pinged: bool = False) -> DeliveryResult:
    """Send `message` to every surface that is on for its source. Never raises for a surface's sake.

    Args:
        message: what to send.
        workspace: the install root; defaults to `MINERU_HOME`.
        surfaces: only these, for a message the others already have. One that is off stays off.
        already_pinged: the sender already rang the phone for this message.
    Returns:
        One outcome per surface tried; `.succeeded` when at least one delivered.
    """
    root = workspace_root() if workspace is None else Path(workspace)
    routing = load_routing_or_everything_on(root)
    return_by = time.monotonic() + RETURN_BY_SECONDS[message.media_kind]
    settled_early: Dict[str, SurfaceOutcome] = {}
    attempts: Dict[str, SurfaceAttempt] = {}
    names = [name for name in surface_names() if surfaces is None or name in surfaces]
    for name in names:
        if not routing.is_on(name, message.source):
            settled_early[name] = SurfaceOutcome(name, OutcomeStatus.OFF)
            continue
        try:
            attempt = SurfaceAttempt(name, load_surface(name), message, DeliveryContext(root, already_pinged))
        except Exception as load_error:   # its module is broken, or no thread could start
            settled_early[name] = SurfaceOutcome(name, OutcomeStatus.FAILED, type(load_error).__name__)
            continue
        attempts[name] = attempt
        attempt.settled.wait(attempt.surface.first_wait_seconds(message))
        already_pinged = already_pinged or attempt.surface.phone_buzzed
    wait_for_stragglers(list(attempts.values()), return_by)
    result = DeliveryResult([settled_early.get(name) or attempts[name].outcome_or_timeout()
                             for name in names])
    report_failures(result, [name for name, attempt in attempts.items() if attempt.quiet], message.source)
    return result
