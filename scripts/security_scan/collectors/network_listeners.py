"""Collector: listening TCP/UDP sockets with owning executable and bind scope.

Python 3.9 compatible (see config.py).

Identity = (protocol, executable path, port, scope). Kernel-assigned high ports
collapse to "ephemeral" and PIDs are never part of identity, so a restart of the
same program is not a finding. A new listener on all interfaces is `high`.
Observational: a program that is not running today is not reported as removed.
"""

from typing import Dict

from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, make_item
from security_scan.socket_table import BindScope, classify_bind_scope, identity_port, protocol_family

SOURCE = "netstat"


def collect(context: MachineContext) -> CollectorResult:
    """One item per distinct (protocol, executable, port, scope) listening socket."""
    if context.sockets is None:
        return CollectorResult(complete=False, errors=["socket table unavailable: %s" % context.setup_errors.get(
            "sockets", "unknown")])
    items = {}  # type: Dict[str, dict]
    for row in context.sockets:
        if not row.is_listening:
            continue
        executable = context.identity_executable_of(row.pid, row.process_name)
        scope = classify_bind_scope(row.local_host)
        protocol = protocol_family(row.protocol)
        port = identity_port(row.local_port)
        item_id = "%s|%s|%s|%s" % (protocol, executable, port, scope.value)
        if item_id in items:
            continue
        items[item_id] = make_item(
            item_id, SOURCE,
            facts={"protocol": protocol, "executable": executable, "port": port, "scope": scope.value},
            info={"process_name": row.process_name, "bound_address_kind": "wildcard" if row.local_host == "*" else "specific"},
            alert_high=scope == BindScope.LAN_OR_ALL,
        )
    return CollectorResult(items=sorted(items.values(), key=lambda item: item["id"]), report_removed=False)
