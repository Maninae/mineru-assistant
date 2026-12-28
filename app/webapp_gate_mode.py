"""Which passphrase-gate mode this install runs in, and what follows from it (contracts #12, #14, #10a).

`MINERU_WEBAPP_PASSPHRASE_GATE` is read once, at first use:

- `auto` (default): the Keychain decides, as before. A hash means the gate is on;
  no hash means option A (briefs open on the tailnet, chat 404s), so an install
  that never configured anything never serves an open AI session.
- `off`: the operator chose no passphrase. No Keychain read, no lock screen, and
  web chat is ON: the tailnet (`tailscale serve`, never Funnel) is the boundary,
  enforced per request by `request_admitted_without_gate` (Funnel traffic carries
  no identity header, so a `tailscale funnel` on the port publishes nothing).
- `on`: the hash is required; a missing hash fails closed (gate on, every unlock fails).
- Anything else: a warning, then `auto`.

Leaf module (stdlib only, no app imports) so `unlock_gate` can import it.
Python 3.9-compatible.
"""

import logging
import os
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

GATE_MODE_ENV = "MINERU_WEBAPP_PASSPHRASE_GATE"
MODE_AUTO = "auto"
MODE_OFF = "off"
MODE_ON = "on"
KNOWN_MODES = frozenset({MODE_AUTO, MODE_OFF, MODE_ON})

# The only suffix a served name may carry while the gate is off: a tailnet name.
TAILNET_NAME_SUFFIX = ".ts.net"
# `tailscale serve` sets this for requests from user-owned devices and replaces any copy the client sent.
TAILSCALE_USER_LOGIN_HEADER = "Tailscale-User-Login"
LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "[::1]"})
# Serve always sets this; a request without it reached the loopback port directly (a process on this Mac).
FORWARDED_FOR_HEADER = "X-Forwarded-For"
# The one-time /secret flow keeps its own token and blocks (secret_store_endpoint.py), gate or not.
SECRET_EXACT_PATHS = frozenset({"/secret", "/secret/"})
SECRET_PATH_PREFIXES = ("/api/secret/", "/static/secret/")

CONFIGURED_MODE: Optional[str] = None


def parse_gate_mode(raw_value: Optional[str]) -> str:
    """The mode for one raw env value: empty means `auto`; an unknown value warns and means `auto`."""
    value = (raw_value or "").strip().lower()
    if not value:
        return MODE_AUTO
    if value not in KNOWN_MODES:
        logger.warning("%s=%r is not auto/off/on; using auto", GATE_MODE_ENV, value[:20])
        return MODE_AUTO
    return value


def configured_mode() -> str:
    """The process's mode (parsed from the environment on first call, then fixed)."""
    global CONFIGURED_MODE
    if CONFIGURED_MODE is None:
        CONFIGURED_MODE = parse_gate_mode(os.environ.get(GATE_MODE_ENV))
    return CONFIGURED_MODE


def set_mode(mode: Optional[str]) -> None:
    """Pin the mode (tests), or None to re-read the environment on next use."""
    global CONFIGURED_MODE
    CONFIGURED_MODE = None if mode is None else parse_gate_mode(mode)


def is_gate_off_by_config() -> bool:
    """True when the operator turned the passphrase off (`off`)."""
    return configured_mode() == MODE_OFF


def hostname_without_port(name: str) -> str:
    """`a.ts.net:8443` -> `a.ts.net` (bracketed IPv6 kept whole)."""
    if name.startswith("["):
        return name.split("]", 1)[0] + "]"
    return name.rsplit(":", 1)[0] if name.count(":") == 1 else name


def non_tailnet_served_names(tailnet_hostname: str, serve_hostnames: Iterable[str]) -> list:
    """Configured served names that are not `*.ts.net` (empty list: the gate may be off)."""
    names = [tailnet_hostname] if tailnet_hostname else []
    names.extend(name for name in serve_hostnames if name)
    bad = []
    for name in names:
        host = hostname_without_port(name.strip().lower()).rstrip(".")
        if not host.endswith(TAILNET_NAME_SUFFIX) or host == TAILNET_NAME_SUFFIX.lstrip("."):
            bad.append(name)
    return bad


def request_is_owner_without_gate(headers, host: Optional[str]) -> bool:
    """Gate off only: is this request from one of the tailnet's user devices, or from this Mac?

    Connection hygiene only (#10a: owner connections are never evicted); never
    authentication. The login value is never logged or returned.
    """
    if has_tailnet_login(headers):
        return True
    return hostname_without_port((host or "").strip().lower()) in LOOPBACK_HOSTNAMES


def has_tailnet_login(headers) -> bool:
    """True when `tailscale serve` vouched for a user-owned device (Funnel and tagged nodes never get one)."""
    login = headers.get(TAILSCALE_USER_LOGIN_HEADER) if headers is not None else None
    return isinstance(login, str) and bool(login.strip())


def is_direct_loopback(headers, host: Optional[str]) -> bool:
    """A loopback Host with no forwarding header: a local process, not anything that came through serve."""
    if headers is not None and headers.get(FORWARDED_FOR_HEADER) is not None:
        return False
    return hostname_without_port((host or "").strip().lower()) in LOOPBACK_HOSTNAMES


def is_secret_path(path: str) -> bool:
    """The /secret store routes and their own static files."""
    return path in SECRET_EXACT_PATHS or path.startswith(SECRET_PATH_PREFIXES)


def request_admitted_without_gate(headers, host: Optional[str], path: str) -> bool:
    """Gate off by config: may this request reach any route? (The per-request Funnel guard.)

    - a tailnet user device: serve sets `Tailscale-User-Login` and strips client copies;
    - a direct loopback connection (no `X-Forwarded-For`; a Funnel client can forge Host, not that);
    - the /secret routes, which keep their own one-time token and blocks.
    Everything else (Funnel, tagged devices) is refused. The login value is never logged.
    """
    return has_tailnet_login(headers) or is_direct_loopback(headers, host) or is_secret_path(path)
