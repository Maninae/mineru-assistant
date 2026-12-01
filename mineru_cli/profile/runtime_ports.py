"""Per-install runtime endpoints: the web app port, the browser-server port, its pid file.

Leaf module (stdlib only) shared by the render context (`install/context.py`),
`profile init` (`profile/onboarding.py`), and the machine census
(`profile/machine_census.py`). Two installs on one Mac must not share any of these:
the second install's `browser` would otherwise drive the first install's logged-in
Chromium, and two web apps cannot bind one port.

- The defaults are the values a single-install machine has always used, so an
  install whose profile.yaml sets neither key renders exactly as before.
- Profile extras keys: `webapp_port`, `browser_port`.
"""

from pathlib import Path
from typing import Any, Mapping, Optional, Union

DEFAULT_WEBAPP_PORT = 5195
DEFAULT_BROWSER_PORT = 9471

WEBAPP_PORT_EXTRAS_KEY = "webapp_port"
BROWSER_PORT_EXTRAS_KEY = "browser_port"

# Unprivileged range only: a profile.yaml typo like `80` should fail loud, not
# silently need root to bind.
MIN_PORT = 1024
MAX_PORT = 65535

# Relative to the install root. One per install, so two browser servers never
# fight over a shared /tmp file.
BROWSER_PID_FILE_RELPATH = "cache/browser-server.pid"

# Optional extras: an absolute directory Claude Code uses instead of `~/.claude`
# for this install's daemon and scheduled jobs. Off by default.
CLAUDE_CONFIG_DIR_EXTRAS_KEY = "claude_config_dir"


def coerce_port(value: Any, *, field_name: str) -> int:
    """Return `value` as a port number, raising `ValueError` naming the field.

    Accepts ints and digit strings (YAML may hand either back).
    """
    if isinstance(value, bool):
        raise ValueError(f"profile extras `{field_name}` must be a port number, got {value!r}")
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"profile extras `{field_name}` must be a port number, got {value!r}"
        ) from None
    if not MIN_PORT <= port <= MAX_PORT:
        raise ValueError(
            f"profile extras `{field_name}` must be in {MIN_PORT}-{MAX_PORT}, got {port}"
        )
    return port


def webapp_port_from_extras(extras: Mapping[str, Any]) -> int:
    """The install's web app port: `webapp_port` extras, else the default."""
    if WEBAPP_PORT_EXTRAS_KEY not in extras:
        return DEFAULT_WEBAPP_PORT
    return coerce_port(extras[WEBAPP_PORT_EXTRAS_KEY], field_name=WEBAPP_PORT_EXTRAS_KEY)


def browser_port_from_extras(extras: Mapping[str, Any]) -> int:
    """The install's browser-server port: `browser_port` extras, else the default."""
    if BROWSER_PORT_EXTRAS_KEY not in extras:
        return DEFAULT_BROWSER_PORT
    return coerce_port(extras[BROWSER_PORT_EXTRAS_KEY], field_name=BROWSER_PORT_EXTRAS_KEY)


def browser_pid_file_for(workspace: Union[str, Path]) -> str:
    """The browser-server pid file path for an install rooted at `workspace`."""
    return f"{str(workspace).rstrip('/')}/{BROWSER_PID_FILE_RELPATH}"


def claude_config_dir_from_extras(extras: Mapping[str, Any]) -> Optional[str]:
    """The profile's `claude_config_dir` (trailing `/` stripped), or None when unset.

    Raises:
        ValueError: a relative path (Claude Code does no `~` expansion).
    """
    raw = extras.get(CLAUDE_CONFIG_DIR_EXTRAS_KEY)
    if raw in (None, ""):
        return None
    value = str(raw)
    if not Path(value).is_absolute():
        raise ValueError(
            f"profile extras `{CLAUDE_CONFIG_DIR_EXTRAS_KEY}` must be an absolute "
            f"path (Claude Code does no ~ expansion), got {value!r}"
        )
    return value.rstrip("/")
