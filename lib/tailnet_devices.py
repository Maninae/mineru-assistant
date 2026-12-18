"""Map a tailnet address to one device: its key (the node's IPv4) and its name, from `tailscale status`.

Every tailnet node has an IPv4 and an IPv6 address. Keyed on the raw address, one device would count as two
for the /secret bad-token block (twice the misses before a block, and two "devices" toward the global
backstop). This directory folds both addresses into one key and gives alerts a readable device name: the
first label of the node's MagicDNS name ([a-z0-9-] only), never the self-reported HostName, which any
node can set to arbitrary text (a URL, a newline, a NUL) that would land in Telegram.

- Source: `<tailscale> status --json` (the node's own view of its tailnet; read-only, ~25 ms), cached for
  CACHE_SECONDS; an address not in the cache triggers at most one refresh per REFRESH_MIN_INTERVAL_SECONDS.
- The CLI path comes from MINERU_TAILSCALE_BIN, else the macOS app's bundled CLI. When the CLI is missing,
  slow or returns garbage, every address falls back to itself (the block still works, per address).
- Never raises; thread-safe.

Python 3.9-compatible. Stdlib only.
"""

import ipaddress
import json
import re
import logging
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

DEFAULT_TAILSCALE_BIN = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
CACHE_SECONDS = 300
REFRESH_MIN_INTERVAL_SECONDS = 30
STATUS_TIMEOUT_SECONDS = 3
DNS_LABEL_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


@dataclass(frozen=True)
class DeviceIdentity:
    """`key`: block key (node IPv4, else the address; None when untrusted). `label`: DNS label. `addresses`: all of the node's."""

    key: Optional[str]
    label: Optional[str]
    addresses: Tuple[str, ...] = ()


def canonical_address(address: str) -> Optional[str]:
    try:
        return str(ipaddress.ip_address(address.strip()))
    except (ValueError, AttributeError):
        return None


def parse_status(status: Dict) -> Dict[str, DeviceIdentity]:
    """address -> DeviceIdentity for Self and every peer; malformed nodes are skipped."""
    nodes = [status.get("Self")]
    if isinstance(status.get("Peer"), dict):
        nodes += list(status["Peer"].values())
    mapping: Dict[str, DeviceIdentity] = {}
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("TailscaleIPs"), list):
            continue
        addresses = [canonical_address(raw) for raw in node["TailscaleIPs"] if isinstance(raw, str)]
        addresses = [address for address in addresses if address]
        if not addresses:
            continue
        ipv4 = [address for address in addresses if "." in address]
        key = ipv4[0] if ipv4 else addresses[0]
        dns_name = node.get("DNSName") if isinstance(node.get("DNSName"), str) else ""
        first_label = dns_name.split(".", 1)[0]
        label = first_label if DNS_LABEL_PATTERN.fullmatch(first_label) else None
        for address in addresses:
            mapping[address] = DeviceIdentity(key=key, label=label, addresses=tuple(addresses))
    return mapping


class TailnetDeviceDirectory:
    """Cached address -> device lookup over `tailscale status --json`."""

    def __init__(self, tailscale_bin: Optional[str] = None, clock: Callable[[], float] = time.time) -> None:
        self.tailscale_bin = tailscale_bin or os.environ.get("MINERU_TAILSCALE_BIN", DEFAULT_TAILSCALE_BIN)
        self.clock = clock
        self.lock = threading.Lock()
        self.mapping: Dict[str, DeviceIdentity] = {}
        self.loaded_at: Optional[float] = None
        self.last_attempt_at: Optional[float] = None

    def resolve(self, address: Optional[str]) -> DeviceIdentity:
        """The device for `address`; the address itself when unknown; key None when `address` is None/invalid."""
        canonical = canonical_address(address) if isinstance(address, str) else None
        if canonical is None:
            return DeviceIdentity(key=None, label=None)
        with self.lock:
            now = self.clock()
            stale = self.loaded_at is None or now - self.loaded_at >= CACHE_SECONDS
            missing = canonical not in self.mapping
            may_refresh = self.last_attempt_at is None or now - self.last_attempt_at >= REFRESH_MIN_INTERVAL_SECONDS
            if (stale or missing) and may_refresh:
                self.refresh(now)
            return self.mapping.get(canonical, DeviceIdentity(key=canonical, label=None, addresses=(canonical,)))

    def refresh(self, now: float) -> None:
        """Reload the mapping; on any failure keep the old one (callers hold the lock)."""
        self.last_attempt_at = now
        try:
            result = subprocess.run(
                [self.tailscale_bin, "status", "--json"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=STATUS_TIMEOUT_SECONDS,
            )
            status = json.loads(result.stdout) if result.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError) as status_error:
            logger.warning("tailnet device lookup unavailable (%s); using raw addresses", type(status_error).__name__)
            return
        if not isinstance(status, dict):
            logger.warning("tailnet device lookup returned nothing usable; using raw addresses")
            return
        self.mapping = parse_status(status)
        self.loaded_at = now
