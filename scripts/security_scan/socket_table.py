"""Every TCP/UDP socket on the machine with its owning process, from `netstat -anv`.

Python 3.9 compatible (see config.py).

`netstat -anv` is used instead of `lsof` because it lists sockets of every user
(root daemons included) without sudo, with a `process:pid` column. Its quirks:
  - addresses are "host.port" and long IPv6 hosts are truncated (the port survives);
  - the process name can contain spaces ("Google Chrome He:896") and is truncated;
  - UDP rows have no state column.
The executable path comes from `ps` (process_inventory), keyed by pid.
"""

import ipaddress
import re
from dataclasses import dataclass
from enum import Enum
from typing import List, Optional, Tuple

from security_scan.config import EPHEMERAL_PORT_FLOOR, TAILNET_IPV4_NETWORK, TAILNET_IPV6_NETWORK

NETSTAT_TCP_ARGV = ["/usr/sbin/netstat", "-anv", "-p", "tcp"]
NETSTAT_UDP_ARGV = ["/usr/sbin/netstat", "-anv", "-p", "udp"]
NETSTAT_COUNTER_COLUMNS = 4  # rxbytes, txbytes, rhiwat, shiwat
PROCESS_PID_PATTERN = re.compile(r"^(.*):(\d+)$")
TAILNET_IPV6_PREFIX = "fd7a:115c:a1e0:"
TAILNET_IPV4 = ipaddress.ip_network(TAILNET_IPV4_NETWORK)
TAILNET_IPV6 = ipaddress.ip_network(TAILNET_IPV6_NETWORK)


class BindScope(str, Enum):
    """Who can reach a listening socket, by the address it is bound to."""

    LOOPBACK = "loopback"
    TAILNET = "tailnet"
    LAN_OR_ALL = "lan-or-all-interfaces"


@dataclass
class SocketRow:
    """One netstat row: protocol, endpoints, TCP state (UDP: ""), owning process."""

    protocol: str
    local_host: str
    local_port: str
    remote_host: str
    remote_port: str
    state: str
    process_name: str
    pid: Optional[int]

    @property
    def is_listening(self) -> bool:
        """TCP LISTEN, or a UDP socket bound to a port with no fixed peer."""
        if self.protocol.startswith("tcp"):
            return self.state == "LISTEN"
        return self.remote_host == "*" and self.local_port not in ("*", "")

    @property
    def is_established(self) -> bool:
        """TCP connection with a live peer."""
        return self.protocol.startswith("tcp") and self.state == "ESTABLISHED"


def split_host_port(endpoint: str) -> Tuple[str, str]:
    """"127.0.0.1.8080" -> ("127.0.0.1", "8080"); "*.*" -> ("*", "*")."""
    if "." not in endpoint:
        return endpoint, ""
    host, port = endpoint.rsplit(".", 1)
    return host, port


def parse_netstat_line(line: str) -> Optional[SocketRow]:
    """Parse one `netstat -anv` data row; header and malformed rows yield None."""
    fields = line.split()
    if len(fields) < 6 or not (fields[0].startswith("tcp") or fields[0].startswith("udp")):
        return None
    protocol = fields[0]
    local_host, local_port = split_host_port(fields[3])
    remote_host, remote_port = split_host_port(fields[4])
    has_state = protocol.startswith("tcp")
    state = fields[5] if has_state else ""
    process_start = (6 if has_state else 5) + NETSTAT_COUNTER_COLUMNS
    name_tokens = []  # type: List[str]
    pid = None  # type: Optional[int]
    for token in fields[process_start:]:
        name_tokens.append(token)
        match = PROCESS_PID_PATTERN.match(" ".join(name_tokens))
        if match:
            pid = int(match.group(2))
            name_tokens = [match.group(1)]
            break
    process_name = " ".join(name_tokens) if pid is not None else ""
    return SocketRow(protocol, local_host, local_port, remote_host, remote_port, state, process_name, pid)


def parse_netstat_output(text: str) -> List[SocketRow]:
    """All parsable rows of one netstat invocation."""
    rows = []  # type: List[SocketRow]
    for line in text.splitlines():
        row = parse_netstat_line(line)
        if row is not None:
            rows.append(row)
    return rows


def classify_bind_scope(host: str) -> BindScope:
    """Loopback / tailnet / everything else (a LAN address or all interfaces)."""
    if host in ("127.0.0.1", "::1", "localhost") or host.startswith("127."):
        return BindScope.LOOPBACK
    if host.lower().startswith(TAILNET_IPV6_PREFIX):
        return BindScope.TAILNET
    try:
        address = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return BindScope.LAN_OR_ALL
    if address.version == 4 and address in TAILNET_IPV4:
        return BindScope.TAILNET
    if address.version == 6 and address in TAILNET_IPV6:
        return BindScope.TAILNET
    return BindScope.LAN_OR_ALL


def identity_port(port: str) -> str:
    """Port as used in an item identity: kernel-assigned high ports collapse to "ephemeral"."""
    if port.isdigit() and int(port) >= EPHEMERAL_PORT_FLOOR:
        return "ephemeral"
    return port


def protocol_family(protocol: str) -> str:
    """"tcp4"/"tcp46"/"tcp6" -> "tcp"; same for udp."""
    return "tcp" if protocol.startswith("tcp") else "udp"
