"""Wait until the things recovery depends on are there: network, Tailscale, external volumes.

Python 3.9 compatible. Polls up to PRECONDITION_BUDGET_SECONDS; whatever is still missing is
reported and the recovery goes on without it.

- Tailscale can come back "Stopped" after a reboot although it was up before. A bare
  `tailscale up` (NO flags: any flag makes the CLI compare and possibly refuse the saved
  settings) turns it on with its saved settings. Tried once, only from state Stopped, only when
  `bring_up_tailscale` is true. NeedsLogin is the operator's to fix.
- The macOS app's binary only behaves as a CLI without a terminal when TAILSCALE_BE_CLI is set;
  under launchd it otherwise tries to start the GUI and prints no JSON.
- Volumes are looked up in `/sbin/mount` output. The doctor never opens a path on a removable
  volume: that can raise a permission dialog and hang.
"""

import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from health_watchdog.subprocess_deadline import CommandOutcome, run_with_deadline
from recovery_doctor.settings import (
    MODEL_API_HOST, NETWORK_EXTRA_WAIT_SECONDS,
    PRECONDITION_BUDGET_SECONDS, PRECONDITION_POLL_SECONDS, QUICK_COMMAND_DEADLINE_SECONDS,
    TAILSCALE_UP_DEADLINE_SECONDS, Settings,
)

MOUNT_BIN = "/sbin/mount"
NC_BIN = "/usr/bin/nc"
TAILSCALE_RUNNING = "Running"
TAILSCALE_STOPPED = "Stopped"
MOUNT_POINT_PATTERN = re.compile(r" on (/.*) \([^()]*\)$")

CommandRunner = Callable[[List[str], float], CommandOutcome]


@dataclass
class PreconditionReport:
    """What was ready, what was not, and what the doctor did about it."""

    missing: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    waited_seconds: float = 0.0
    tailscale_state: str = ""


def run_tool(argv: List[str], deadline: float) -> CommandOutcome:
    """`run_with_deadline` with the one variable the Tailscale binary needs under launchd."""
    return run_with_deadline(argv, deadline, env=dict(os.environ, TAILSCALE_BE_CLI="1"))


def network_is_up(host: str, run: CommandRunner) -> bool:
    """TCP connect to <host>:443 in a child, so a stuck DNS lookup cannot hang the doctor."""
    return run([NC_BIN, "-z", "-G", "5", host, "443"], QUICK_COMMAND_DEADLINE_SECONDS).succeeded


def tailscale_state(binary: str, run: CommandRunner) -> str:
    """BackendState from `tailscale status --json` (it exits nonzero when stopped; the JSON still prints)."""
    outcome = run([binary, "status", "--json"], QUICK_COMMAND_DEADLINE_SECONDS)
    try:
        return str(json.loads(outcome.stdout).get("BackendState") or "unknown")
    except (ValueError, AttributeError):
        return "unknown"


def mounted_volumes(mount_text: str) -> List[str]:
    """Mount points in `/sbin/mount` output."""
    matches = (MOUNT_POINT_PATTERN.search(line) for line in mount_text.splitlines())
    return [match.group(1) for match in matches if match]


def missing_preconditions(settings: Settings, run: CommandRunner, report: PreconditionReport) -> List[str]:
    """One pass over every check; updates the Tailscale state on the report."""
    missing = []  # type: List[str]
    if settings.network_probe_host and not network_is_up(settings.network_probe_host, run):
        missing.append("network")
    if settings.tailscale_bin:
        report.tailscale_state = tailscale_state(settings.tailscale_bin, run)
        if report.tailscale_state != TAILSCALE_RUNNING:
            missing.append("Tailscale (%s)" % report.tailscale_state)
    if settings.required_volumes:
        mounted = mounted_volumes(run([MOUNT_BIN], QUICK_COMMAND_DEADLINE_SECONDS).stdout)
        missing.extend("volume %s" % volume for volume in settings.required_volumes if volume not in mounted)
    return missing


def wait_for_preconditions(
    settings: Settings, dry_run: bool, run: Optional[CommandRunner] = None,
    sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
) -> PreconditionReport:
    """Poll until nothing is missing or the budget is spent; a dry run looks once and acts on nothing."""
    runner = run if run is not None else run_tool
    report = PreconditionReport()
    started = clock()
    up_attempted = False
    while True:
        report.missing = missing_preconditions(settings, runner, report)
        stopped = report.tailscale_state == TAILSCALE_STOPPED
        if stopped and settings.bring_up_tailscale and not up_attempted:
            up_attempted = True
            if dry_run:
                report.notes.append("Tailscale is stopped; would run `tailscale up`")
            else:
                outcome = runner([settings.tailscale_bin, "up"], TAILSCALE_UP_DEADLINE_SECONDS)
                report.notes.append("Tailscale was stopped after the restart; `tailscale up` %s"
                                    % ("ran" if outcome.succeeded else "failed (%s)" % outcome.status))
                continue
        report.waited_seconds = clock() - started
        if not report.missing or dry_run or report.waited_seconds >= PRECONDITION_BUDGET_SECONDS:
            return report
        sleep(PRECONDITION_POLL_SECONDS)


def wait_for_model_network(
    settings: Settings, dry_run: bool, run: Optional[CommandRunner] = None,
    sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
) -> Tuple[bool, float]:
    """(reachable, seconds waited) for the chat and model hosts, right before the report goes out.

    A turn started offline fails and still uses up the report, and every late job needs the model.
    An empty `network_probe_host` turns the check off.
    """
    if not settings.network_probe_host:
        return True, 0.0
    runner = run if run is not None else run_tool
    started = clock()
    while True:
        reachable = all(network_is_up(host, runner) for host in (settings.network_probe_host, MODEL_API_HOST))
        waited = clock() - started
        if reachable or dry_run or waited >= NETWORK_EXTRA_WAIT_SECONDS:
            return reachable, waited
        sleep(PRECONDITION_POLL_SECONDS)


def serve_targets(serve_status: Dict[str, object]) -> Dict[str, str]:
    """"host:port" -> local origin it proxies to, from `tailscale serve status --json` (services included)."""
    targets = {}  # type: Dict[str, str]
    sections = [serve_status]
    services = serve_status.get("Services")
    if isinstance(services, dict):
        sections.extend(section for section in services.values() if isinstance(section, dict))
    for section in sections:
        web = section.get("Web")
        for address, config in (web.items() if isinstance(web, dict) else []):
            handlers = config.get("Handlers") if isinstance(config, dict) else None
            root = handlers.get("/") if isinstance(handlers, dict) else None
            proxy = root.get("Proxy") if isinstance(root, dict) else None
            if isinstance(proxy, str) and proxy:
                targets[str(address)] = proxy
    return targets


def read_serve_targets(binary: str, run: Optional[CommandRunner] = None) -> Optional[Dict[str, str]]:
    """Parsed serve config, or None when the CLI could not answer."""
    runner = run if run is not None else run_tool
    outcome = runner([binary, "serve", "status", "--json"], QUICK_COMMAND_DEADLINE_SECONDS)
    try:
        parsed = json.loads(outcome.stdout)
    except ValueError:
        return None
    return serve_targets(parsed) if outcome.succeeded and isinstance(parsed, dict) else None
