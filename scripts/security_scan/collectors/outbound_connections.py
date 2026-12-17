"""Collector: which programs hold established outbound TCP connections right now.

Python 3.9 compatible (see config.py).

Aggregated per executable: identity = executable path, so a NEW program talking to
the network is the finding, not every new IP. Remote ports and the count of distinct
remote hosts are info only (they change every minute). Connections to loopback and
inbound connections to a local listening port are not outbound and are skipped, as
are Apple daemons on SIP-protected paths (config.SIP_PROTECTED_DAEMON_PREFIXES).
"""

from typing import Dict, Set

from security_scan.config import SIP_PROTECTED_DAEMON_PREFIXES
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, make_item
from security_scan.socket_table import BindScope, classify_bind_scope

MAX_REMOTE_PORTS_LISTED = 10


def collect(context: MachineContext) -> CollectorResult:
    """One item per executable with at least one established outbound connection."""
    if context.sockets is None:
        return CollectorResult(complete=False, errors=["socket table unavailable: %s" % context.setup_errors.get(
            "sockets", "unknown")])
    listening_ports = {row.local_port for row in context.sockets if row.is_listening}
    ports_by_executable = {}  # type: Dict[str, Set[str]]
    remotes_by_executable = {}  # type: Dict[str, Set[str]]
    for row in context.sockets:
        if not row.is_established or classify_bind_scope(row.remote_host) == BindScope.LOOPBACK:
            continue
        if row.local_port in listening_ports:
            continue
        if context.executable_of(row.pid, row.process_name).startswith(SIP_PROTECTED_DAEMON_PREFIXES):
            continue
        executable = context.identity_executable_of(row.pid, row.process_name)
        ports_by_executable.setdefault(executable, set()).add(row.remote_port)
        remotes_by_executable.setdefault(executable, set()).add(row.remote_host)
    result = CollectorResult(report_removed=False)
    for executable in sorted(ports_by_executable):
        ports = sorted(ports_by_executable[executable], key=lambda port: (len(port), port))
        result.items.append(make_item(
            "outbound|%s" % executable, "netstat", facts={"executable": executable},
            info={"remote_ports": ports[:MAX_REMOTE_PORTS_LISTED],
                  "distinct_remotes": len(remotes_by_executable[executable])}))
    return result
