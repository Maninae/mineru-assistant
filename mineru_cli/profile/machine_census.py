"""Find the other installs on this Mac and the ports they claim.

`profile init` uses this to give a new install its own web app and browser
ports, and to learn whether it is the first install on the machine (the only
one allowed to read the shared Messages database by default).

Where installs are found (read-only, never written):
  - `<home>/.mineru` when it holds a `profiles/` dir (the default root);
  - every `MINERU_HOME` exported by a plist in `<home>/Library/LaunchAgents`;
  - the root being initialized (its existing profiles still claim ports).

What a root claims: for each `profiles/*/profile.yaml`, its `webapp_port` /
`browser_port` extras, or the defaults when absent (an install that predates
the keys binds the defaults). Plus any `MINERU_WEBAPP_PORT` /
`MINERU_BROWSER_PORT` a LaunchAgents plist exports.

`MINERU_MACHINE_CENSUS_HOME` swaps the scanned home folder (tests and
sandboxed rehearsals point it at an empty dir so the real machine is never
consulted).
"""

import logging
import os
import plistlib
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, List, Optional, Set

import yaml

from mineru_cli.profile.runtime_ports import (
    BROWSER_PORT_EXTRAS_KEY,
    DEFAULT_BROWSER_PORT,
    DEFAULT_WEBAPP_PORT,
    MAX_PORT,
    WEBAPP_PORT_EXTRAS_KEY,
    coerce_port,
)

logger = logging.getLogger(__name__)

CENSUS_HOME_ENV_VAR = "MINERU_MACHINE_CENSUS_HOME"
DEFAULT_ROOT_DIRNAME = ".mineru"
LAUNCH_AGENTS_RELPATH = "Library/LaunchAgents"
PLIST_PORT_ENV_KEYS = ("MINERU_WEBAPP_PORT", "MINERU_BROWSER_PORT")
# How far above the default a free port is searched for before giving up.
PORT_SEARCH_SPAN = 200
LOOPBACK_HOST = "127.0.0.1"


@dataclass
class MachineCensus:
    """What `profile init` needs to know about the rest of the machine.

    Attributes:
        install_roots: every install root found (resolved), including the
            one being initialized when it already has profiles.
        claimed_ports: ports some install's profile or plist already uses.
    """

    install_roots: List[Path] = field(default_factory=list)
    claimed_ports: Set[int] = field(default_factory=set)

    def other_install_roots(self, this_root: Path) -> List[Path]:
        """Install roots other than `this_root`."""
        this = this_root.expanduser().resolve()
        return [root for root in self.install_roots if root != this]


def census_home() -> Path:
    """The home folder to scan: `MINERU_MACHINE_CENSUS_HOME`, else the user's."""
    override = os.environ.get(CENSUS_HOME_ENV_VAR)
    return Path(override).expanduser() if override else Path.home()


def take_machine_census(this_root: Path, home: Optional[Path] = None) -> MachineCensus:
    """Scan the machine for install roots and the ports they claim.

    Args:
        this_root: the root being initialized (scanned too, for siblings).
        home: home folder to scan; defaults to `census_home()`.
    """
    scan_home = home if home is not None else census_home()
    census = MachineCensus()
    candidate_roots: List[Path] = [scan_home / DEFAULT_ROOT_DIRNAME, this_root]
    for plist_env in _launch_agent_envs(scan_home / LAUNCH_AGENTS_RELPATH):
        root = plist_env.get("MINERU_HOME")
        if isinstance(root, str) and root:
            candidate_roots.append(Path(root))
        for key in PLIST_PORT_ENV_KEYS:
            port = _port_or_none(plist_env.get(key), key)
            if port is not None:
                census.claimed_ports.add(port)

    seen: Set[Path] = set()
    for root in candidate_roots:
        try:
            resolved = root.expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if resolved in seen or not (resolved / "profiles").is_dir():
            continue
        seen.add(resolved)
        profile_ports = list(_profile_ports(resolved))
        if not profile_ports:
            continue
        census.install_roots.append(resolved)
        for port in profile_ports:
            census.claimed_ports.add(port)
    return census


def port_is_free(port: int) -> bool:
    """True when nothing is listening on `127.0.0.1:<port>` right now."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((LOOPBACK_HOST, port))
    except OSError:
        return False
    finally:
        probe.close()
    return True


def pick_port(
    start: int,
    claimed: Iterable[int],
    is_free: Callable[[int], bool] = port_is_free,
) -> int:
    """First port at or above `start` that no install claims and nothing binds.

    Raises:
        RuntimeError: nothing free within `PORT_SEARCH_SPAN` ports.
    """
    taken = set(claimed)
    for port in range(start, min(start + PORT_SEARCH_SPAN, MAX_PORT + 1)):
        if port in taken:
            continue
        if is_free(port):
            return port
    raise RuntimeError(
        f"no free port in {start}-{start + PORT_SEARCH_SPAN - 1}; set "
        "`webapp_port` / `browser_port` in profile.yaml by hand"
    )


def pick_install_ports(
    census: MachineCensus,
    is_free: Callable[[int], bool] = port_is_free,
) -> dict:
    """Pick a web app port and a browser port for a new install.

    Returns `{"webapp_port": int, "browser_port": int}`, never colliding
    with each other or with any claimed port.
    """
    taken = set(census.claimed_ports)
    webapp_port = pick_port(DEFAULT_WEBAPP_PORT, taken, is_free)
    taken.add(webapp_port)
    browser_port = pick_port(DEFAULT_BROWSER_PORT, taken, is_free)
    return {WEBAPP_PORT_EXTRAS_KEY: webapp_port, BROWSER_PORT_EXTRAS_KEY: browser_port}


def _launch_agent_envs(launch_agents_dir: Path) -> List[dict]:
    """`EnvironmentVariables` of every readable plist in the dir."""
    envs: List[dict] = []
    if not launch_agents_dir.is_dir():
        return envs
    for plist_path in sorted(launch_agents_dir.glob("*.plist")):
        try:
            with open(plist_path, "rb") as handle:
                payload = plistlib.load(handle)
        except Exception as exc:  # noqa: BLE001 (best-effort: any unreadable plist, e.g. truncated XML, is skipped)
            logger.debug("census: skipping unreadable plist %s (%s)", plist_path, exc)
            continue
        env = payload.get("EnvironmentVariables") if isinstance(payload, dict) else None
        if isinstance(env, dict):
            envs.append(env)
    return envs


def _profile_ports(root: Path) -> Iterable[int]:
    """Ports claimed by each profile under `<root>/profiles/`."""
    for profile_yaml in sorted((root / "profiles").glob("*/profile.yaml")):
        try:
            data = yaml.safe_load(profile_yaml.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            logger.debug("census: skipping unreadable %s (%s)", profile_yaml, exc)
            continue
        if not isinstance(data, dict):
            continue
        for key, default in (
            (WEBAPP_PORT_EXTRAS_KEY, DEFAULT_WEBAPP_PORT),
            (BROWSER_PORT_EXTRAS_KEY, DEFAULT_BROWSER_PORT),
        ):
            port = _port_or_none(data.get(key, default), key)
            if port is not None:
                yield port


def _port_or_none(value: object, field_name: str) -> Optional[int]:
    """`coerce_port`, but None for absent or malformed values (census is best-effort)."""
    if value is None:
        return None
    try:
        return coerce_port(value, field_name=field_name)
    except ValueError:
        return None
