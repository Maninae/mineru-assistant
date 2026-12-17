"""Collector: Tailscale serve/funnel config, Tailscale SSH, peers, self tags, key expiry.

Python 3.9 compatible (see config.py).

- Serve: one item per served port (node-level and per Tailscale Service); funnel
  (public internet) on any port is a `high` rule violation.
- A NODE-level serve on 443 is a rule violation: on macOS it binds all interfaces,
  so it can be reachable from the LAN/internet, not only the tailnet.
- Peers: identity = stable node id; a new device is `review`. Hostnames are info.
- Absent Tailscale is not an error (the collector notes it and returns no items). The
  binary is taken only from fixed install paths, never from PATH.
Addresses and DNS names are never part of identity.
"""

import json
import os
from typing import Any, Dict, Optional

from security_scan.bounded_io import describe_failure, run_command
from security_scan.config import TAILSCALE_BINARY_CANDIDATES
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, SeverityHint, make_item, make_violation

ALL_INTERFACES_SERVE_PORT = "443"


def find_tailscale_binary() -> Optional[str]:
    """The first standard install location that exists (PATH is never searched: it can hold workspace folders)."""
    for candidate in TAILSCALE_BINARY_CANDIDATES:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def run_json(binary: str, arguments: list, result: CollectorResult, source: str) -> Optional[Any]:
    """Run `tailscale <arguments>` and parse JSON; failures become errors on `source`."""
    outcome = run_command([binary] + arguments)
    if not outcome.succeeded:
        result.errors.append("tailscale %s: %s" % (" ".join(arguments), describe_failure(outcome)))
        result.failed_sources.append(source)
        return None
    try:
        return json.loads(outcome.stdout or "null")
    except ValueError:
        result.errors.append("tailscale %s: output is not JSON" % " ".join(arguments))
        result.failed_sources.append(source)
        return None


def served_ports(serve_config: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """scope ("node" or "svc:<name>") + port -> {"https": bool}, from `serve status --json`."""
    ports = {}  # type: Dict[str, Dict[str, Any]]
    for port, handler in (serve_config.get("TCP") or {}).items():
        ports["node|%s" % port] = {"https": bool((handler or {}).get("HTTPS")), "scope": "node", "port": str(port)}
    for service, config in (serve_config.get("Services") or {}).items():
        for port, handler in ((config or {}).get("TCP") or {}).items():
            ports["%s|%s" % (service, port)] = {"https": bool((handler or {}).get("HTTPS")), "scope": service, "port": str(port)}
    return ports


def funnel_ports(serve_config: Dict[str, Any]) -> list:
    """"host:port" keys with funnel (public internet) enabled."""
    allow = serve_config.get("AllowFunnel") or {}
    return sorted(key.rsplit(":", 1)[-1] for key, enabled in allow.items() if enabled)


def add_serve_items(serve_config: Dict[str, Any], result: CollectorResult) -> None:
    """Served-port items plus the funnel and node-level-443 rule violations."""
    for key, details in sorted(served_ports(serve_config).items()):
        result.items.append(make_item("serve|%s" % key, "serve", facts=details, alert_high=True))
        if details["scope"] == "node" and details["port"] == ALL_INTERFACES_SERVE_PORT:
            result.violations.append(make_violation(
                "tailscale_node_serve_on_443", "node:443",
                "Tailscale serves port 443 at node level, which on macOS binds all interfaces", details))
    for port in funnel_ports(serve_config):
        result.violations.append(make_violation(
            "tailscale_funnel_enabled", "funnel:%s" % port,
            "Tailscale Funnel exposes port %s to the public internet" % port, {"port": port}, SeverityHint.HIGH))


def collect(context: MachineContext) -> CollectorResult:
    """Serve/funnel, SSH, peers, and self node facts."""
    result = CollectorResult()
    binary = find_tailscale_binary()
    if binary is None:
        result.notes.append("Tailscale not installed (no CLI on PATH or at the standard app path)")
        return result
    serve_config = run_json(binary, ["serve", "status", "--json"], result, "serve")
    if isinstance(serve_config, dict):
        add_serve_items(serve_config, result)
    preferences = run_json(binary, ["debug", "prefs"], result, "prefs")
    if isinstance(preferences, dict):
        ssh_on = bool(preferences.get("RunSSH"))
        result.items.append(make_item("tailscale-ssh", "prefs", facts={"enabled": ssh_on}, alert_high=ssh_on))
        result.items.append(make_item("shields-up", "prefs", facts={"enabled": bool(preferences.get("ShieldsUp"))}))
    status = run_json(binary, ["status", "--json"], result, "status")
    if isinstance(status, dict):
        own_node = status.get("Self") or {}
        result.items.append(make_item("self", "status", facts={"tags": sorted(own_node.get("Tags") or [])},
                                      info={"key_expiry": own_node.get("KeyExpiry"), "version": status.get("Version")}))
        for peer in (status.get("Peer") or {}).values():
            node_id = str(peer.get("ID") or peer.get("PublicKey") or "")
            result.items.append(make_item(
                "peer|%s" % node_id, "status", facts={"os": str(peer.get("OS", ""))},
                info={"hostname": peer.get("HostName"), "online": peer.get("Online"), "key_expiry": peer.get("KeyExpiry")}))
    return result
