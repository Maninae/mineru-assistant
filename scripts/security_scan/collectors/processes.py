"""Collector: network-facing processes by signer, odd executable locations, deleted executables.

Python 3.9 compatible (see config.py).

Items (identity never includes a pid):
  - `net-process|<executable>|<signer>` for every process holding a listening socket
    or an established TCP connection, signer from codesign (apple / developer-id:<team>
    / app-store / ad-hoc / unsigned / unknown). New ones are `high` when unsigned, or ad
    hoc outside Homebrew.
  - `hidden-home|<executable>` for executables under a hidden directory directly in
    the home folder (`~/.something/...`); new ones are `high`.
  - `missing-executable|<executable>`: running but the file is gone (often a Homebrew
    upgrade left the old process running; occasionally malware that deleted itself).
Rule violation: any executable running from /tmp, /private/var/tmp, ~/Downloads, /Users/Shared.
A process running from a removable volume is a `review` violation; its file is never
stat'ed or code-signed (path string only).
Observational: identity paths collapse version folders, and a process that is not
running today is not reported as removed.
"""

import os
from pathlib import Path
from typing import Dict, Set

from security_scan.config import HOMEBREW_PREFIXES, SUSPICIOUS_EXECUTABLE_PREFIXES
from security_scan.process_inventory import system_daemon_status
from security_scan.bounded_io import display_path
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, SeverityHint, make_item, make_violation
from security_scan.removable_volumes import is_volume_path_text, is_on_removable_volume


def network_pids(context: MachineContext) -> Set[int]:
    """Pids that listen or hold an established TCP connection."""
    return {row.pid for row in context.sockets or [] if row.pid is not None and (row.is_listening or row.is_established)}


def is_hidden_home_executable(executable: str, home: str) -> bool:
    """True for `~/.<dir>/...` executables (a hidden directory directly under home)."""
    if not executable.startswith(home + "/."):
        return False
    return "/" in executable[len(home) + 1:]


def is_untrusted_signer(signer: str, executable: str) -> bool:
    """Unsigned anywhere, or ad hoc outside Homebrew (whose bottles are all ad hoc signed)."""
    if signer == "unsigned":
        return True
    return signer == "ad-hoc" and not executable.startswith(tuple(prefix + "/" for prefix in HOMEBREW_PREFIXES))


def collect(context: MachineContext) -> CollectorResult:
    """Signer summary for network-facing processes plus location checks over every process."""
    if context.processes is None:
        return CollectorResult(complete=False, errors=["process table unavailable: %s" % context.setup_errors.get(
            "processes", "unknown")])
    result = CollectorResult(report_removed=False)
    if context.sockets is None:
        result.complete = False
        result.errors.append("socket table unavailable; network-facing processes not listed")
    home = str(context.home)
    items = {}  # type: Dict[str, dict]
    for pid in sorted(network_pids(context)):
        record = context.processes.get(pid)
        if record is None:
            continue
        daemon_status = system_daemon_status(record.executable, context.signatures)
        if daemon_status == "exempt":
            continue
        signer = context.signatures.signer_of(record.executable)
        item_id = "net-process|%s|%s" % (context.identity_executable_of(pid, ""), signer)
        items.setdefault(item_id, make_item(item_id, "network-facing", facts={"signer": signer},
                                            info={"user": record.user},
                                            alert_high=daemon_status == "suspicious" or is_untrusted_signer(signer, record.executable)))
    for pid, record in sorted(context.processes.items()):
        executable = record.executable
        shown = display_path(Path(executable))
        identity = context.identity_executable_of(pid, "")
        if is_volume_path_text(executable) or (executable.startswith("/") and is_on_removable_volume(executable)):
            result.violations.append(make_violation(
                "executable_on_removable_volume", shown, "A process is running from a removable volume: %s" % shown,
                {"user": record.user}, SeverityHint.REVIEW))
            continue
        if executable.startswith(SUSPICIOUS_EXECUTABLE_PREFIXES):
            result.violations.append(make_violation(
                "executable_in_suspicious_location", shown,
                "A process is running from %s" % shown, {"user": record.user}))
        if is_hidden_home_executable(executable, home):
            item_id = "hidden-home|%s" % identity
            items.setdefault(item_id, make_item(item_id, "locations", facts={"executable": identity}, alert_high=True))
        if executable.startswith("/") and not os.path.exists(executable):
            item_id = "missing-executable|%s" % identity
            items.setdefault(item_id, make_item(item_id, "locations", facts={"executable": identity}, info={"path": shown}))
    result.items = sorted(items.values(), key=lambda item: item["id"])
    return result

