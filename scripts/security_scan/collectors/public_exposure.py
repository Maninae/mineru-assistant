"""Collector: does a non-loopback or Tailscale-served port answer on this Mac's LAN/global addresses?

Python 3.9 compatible (see config.py).

For every TCP port listening on a non-loopback address (from network_listeners)
and every Tailscale-served port, connect to each of this Mac's global IPv6
addresses and LAN IPv4 addresses with a short timeout. Only ports that ANSWER
become items, identity = (port, address family scope): global addresses rotate,
so they are never stored. ANY port that answers on a global IPv6 address is a `high`
rule violation (a global address is routable from the internet unless a firewall stops it).

Limit: this tests what the socket is bound to, from the Mac itself. It cannot see
the router's firewall, so "answers" means "reachable if the network lets it through".
"""

import ipaddress
import re
import socket
from typing import Dict, List, Set, Tuple

from security_scan.bounded_io import describe_failure, run_command
from security_scan.config import EXPOSURE_CONNECT_TIMEOUT_SECONDS, TAILNET_IPV4_NETWORK, TAILNET_IPV6_NETWORK
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, make_item, make_violation
from security_scan.socket_table import BindScope

IFCONFIG_ARGV = ["/sbin/ifconfig"]
INET_LINE = re.compile(r"^\s+inet\s+(\d+\.\d+\.\d+\.\d+)\s")
INET6_LINE = re.compile(r"^\s+inet6\s+([0-9a-fA-F:]+)(?:%\S+)?\s")
GLOBAL_IPV6, LAN_IPV4 = "global-ipv6", "lan-ipv4"


def parse_own_addresses(text: str) -> Dict[str, List[str]]:
    """{"global-ipv6": [...], "lan-ipv4": [...]} from `ifconfig`, excluding loopback, link-local, tailnet."""
    addresses = {GLOBAL_IPV6: [], LAN_IPV4: []}  # type: Dict[str, List[str]]
    tailnet_v4 = ipaddress.ip_network(TAILNET_IPV4_NETWORK)
    tailnet_v6 = ipaddress.ip_network(TAILNET_IPV6_NETWORK)
    for line in text.splitlines():
        v4 = INET_LINE.match(line)
        if v4:
            address = ipaddress.ip_address(v4.group(1))
            if not address.is_loopback and not address.is_link_local and address not in tailnet_v4:
                addresses[LAN_IPV4].append(str(address))
            continue
        v6 = INET6_LINE.match(line)
        if v6:
            address = ipaddress.ip_address(v6.group(1))
            if address.is_global and address not in tailnet_v6:
                addresses[GLOBAL_IPV6].append(str(address))
    return {scope: sorted(set(values)) for scope, values in addresses.items()}


def port_answers(address: str, port: int) -> bool:
    """True when a TCP connect to address:port succeeds within the timeout."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as probe:
        probe.settimeout(EXPOSURE_CONNECT_TIMEOUT_SECONDS)
        try:
            return probe.connect_ex((address, port)) == 0
        except OSError:
            return False


def ports_to_probe(context: MachineContext) -> Tuple[Set[int], Set[int]]:
    """(all ports to test, the subset Tailscale serves)."""
    candidates = set()  # type: Set[int]
    for item in context.items_of("network_listeners"):
        facts = item["facts"]
        if facts["protocol"] == "tcp" and facts["scope"] != BindScope.LOOPBACK.value and facts["port"].isdigit():
            candidates.add(int(facts["port"]))
    served = set()  # type: Set[int]
    for item in context.items_of("tailscale_state"):
        if item["id"].startswith("serve|") and item["facts"].get("port", "").isdigit():
            served.add(int(item["facts"]["port"]))
    return candidates | served, served


def collect(context: MachineContext) -> CollectorResult:
    """Probe each candidate port on each own address; ephemeral listeners are skipped by identity."""
    result = CollectorResult(report_removed=False)
    outcome = run_command(IFCONFIG_ARGV)
    if not outcome.succeeded:
        return CollectorResult(complete=False, errors=["ifconfig: %s" % describe_failure(outcome)])
    addresses = parse_own_addresses(outcome.stdout)
    ports, served_ports = ports_to_probe(context)
    if context.results.get("network_listeners") is None or not context.results["network_listeners"].complete:
        result.complete = False
    for port in sorted(ports):
        for scope, scope_addresses in sorted(addresses.items()):
            if not any(port_answers(address, port) for address in scope_addresses):
                continue
            served = port in served_ports
            result.items.append(make_item("answers|%d|%s" % (port, scope), scope,
                                          facts={"port": port, "scope": scope}, info={"tailscale_served": served},
                                          alert_high=served))
            if scope == GLOBAL_IPV6:
                result.violations.append(make_violation(
                    "port_answers_on_global_address", "%d|%s" % (port, scope),
                    "Port %d answers on this Mac's global IPv6 address%s" % (
                        port, " (a Tailscale-served port)" if served else ""),
                    {"port": port, "scope": scope, "tailscale_served": served}))
    result.notes.append("probed %d ports on %d global IPv6 and %d LAN IPv4 addresses" % (
        len(ports), len(addresses[GLOBAL_IPV6]), len(addresses[LAN_IPV4])))
    return result
