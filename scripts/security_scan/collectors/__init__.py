"""Collector registry: run order, names, and per-collector deadlines.

Python 3.9 compatible (see config.py).

Each collector is a module with `collect(context) -> CollectorResult`. Order matters:
public_exposure reads network_listeners + tailscale_state, and the indicator
collector (appended by the pipeline, since it needs the workspace's indicators
file) runs last so it can read every earlier collector's items.
Adding a collector: write `collectors/<name>.py`, add it to COLLECTOR_MODULES.
"""

from typing import Callable, List, Tuple

from security_scan.collectors import (
    agent_configuration,
    auth_events,
    credential_files,
    git_remotes,
    installed_software,
    network_listeners,
    network_settings,
    outbound_connections,
    persistence,
    platform_posture,
    privacy_grants,
    processes,
    public_exposure,
    python_startup_hooks,
    shell_startup,
    ssh_remote_access,
    tailscale_state,
)
from security_scan.config import COLLECTOR_DEADLINE_OVERRIDES_SECONDS, COLLECTOR_DEADLINE_SECONDS

INDICATORS_COLLECTOR_NAME = "known_bad_indicators"

COLLECTOR_MODULES = (
    ("network_listeners", network_listeners),
    ("persistence", persistence),
    ("shell_startup", shell_startup),
    ("ssh_remote_access", ssh_remote_access),
    ("agent_configuration", agent_configuration),
    ("git_remotes", git_remotes),
    ("python_startup_hooks", python_startup_hooks),
    ("platform_posture", platform_posture),
    ("tailscale_state", tailscale_state),
    ("public_exposure", public_exposure),
    ("processes", processes),
    ("outbound_connections", outbound_connections),
    ("credential_files", credential_files),
    ("privacy_grants", privacy_grants),
    ("installed_software", installed_software),
    ("network_settings", network_settings),
    ("auth_events", auth_events),
)


def deadline_for(name: str) -> int:
    """Wall-clock budget for one collector."""
    return COLLECTOR_DEADLINE_OVERRIDES_SECONDS.get(name, COLLECTOR_DEADLINE_SECONDS)


def registered_collectors() -> List[Tuple[str, Callable, int]]:
    """(name, collect function, deadline seconds) in run order, excluding the indicator collector."""
    return [(name, module.collect, deadline_for(name)) for name, module in COLLECTOR_MODULES]
