"""Is a project settings.json `env` block exactly the one this engine's installer writes?

Python 3.9 compatible (see config.py). The install (mineru_cli/install/session_settings.py,
MERGE_SETTINGS) writes an `env` block into `<workspace>/.claude/settings.json` so sessions know
which install they belong to. The review agent runs with `--setting-sources project`, so that
block reaches the agent's session; it is accepted only when it is the engine's own block.

The full install context (profile, Keychain account, browser port) is not loadable from the
scanner's Python, so the check is a validated allowlist, not an exact re-render:
- keys: exactly the engine-rendered names (ENGINE_RENDERED_ENV_KEYS, pinned to the installer's
  ENGINE_OWNED_ENV_KEYS by a test that loads the install code);
- path values: equal to what the installer derives from THIS workspace, never on a removable volume;
- other values: digits for the port, a conservative character set for names and prefixes, and
  LAUNCHD_LABEL_PREFIX = MINERU_LAUNCHD_PREFIX + ".".
None of these variables changes what the agent can do: its only shell command is the wrapper,
which runs `env -i` and derives MINERU_HOME from its own location.
"""

import re
from pathlib import Path
from typing import Any, Dict, List

from security_scan.removable_volumes import is_on_removable_volume

# The installer's ENGINE_OWNED_ENV_KEYS (mineru_cli/install/session_settings.py); a test keeps them equal.
ENGINE_RENDERED_ENV_KEYS = (
    "MINERU_HOME",
    "MINERU_PROFILE",
    "MINERU_KEYCHAIN_ACCOUNT",
    "MINERU_INJECT_QUEUE_DIR",
    "MINERU_BROWSER_PORT",
    "MINERU_BROWSER_PID_FILE",
    "MINERU_LAUNCHD_PREFIX",
    "GOG_ACCOUNT",
    "LAUNCHD_LABEL_PREFIX",
)
# Workspace-relative paths the installer renders (install/context.py, profile/runtime_ports.py).
INJECT_QUEUE_RELATIVE_PATH = "cache/inject-queue"
BROWSER_PID_FILE_RELATIVE_PATH = "cache/browser-server.pid"
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SAFE_LAUNCHD_PREFIX = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?){0,15}")
SAFE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63}){1,8}")
MAX_PORT = 65535


def workspace_roots(mineru_home: Path) -> List[str]:
    """The workspace spelled as given and as resolved (the installer may have written either)."""
    roots = [str(mineru_home).rstrip("/"), str(mineru_home.resolve()).rstrip("/")]
    return sorted(set(roots))


def is_rendered_path(value: str, mineru_home: Path, relative: str) -> bool:
    """True when `value` is `<workspace>/<relative>` (or the workspace itself when relative is "")."""
    if is_on_removable_volume(value):
        return False
    return any(value == (root + "/" + relative if relative else root) for root in workspace_roots(mineru_home))


def value_problem(key: str, value: str, env: Dict[str, Any], mineru_home: Path) -> str:
    """Why one engine-owned value is not what the installer renders for this workspace ("" when it is)."""
    if key == "MINERU_HOME":
        return "" if is_rendered_path(value, mineru_home, "") else "is not this workspace"
    if key == "MINERU_INJECT_QUEUE_DIR":
        return "" if is_rendered_path(value, mineru_home, INJECT_QUEUE_RELATIVE_PATH) else "is not <workspace>/%s" % INJECT_QUEUE_RELATIVE_PATH
    if key == "MINERU_BROWSER_PID_FILE":
        return "" if is_rendered_path(value, mineru_home, BROWSER_PID_FILE_RELATIVE_PATH) else "is not <workspace>/%s" % BROWSER_PID_FILE_RELATIVE_PATH
    if key == "MINERU_BROWSER_PORT":
        return "" if value.isdigit() and value.isascii() and 0 < int(value) <= MAX_PORT else "is not a port number"
    if key in ("MINERU_PROFILE", "MINERU_KEYCHAIN_ACCOUNT"):
        return "" if SAFE_NAME.fullmatch(value) else "has characters outside [A-Za-z0-9._-]"
    if key == "MINERU_LAUNCHD_PREFIX":
        return "" if SAFE_LAUNCHD_PREFIX.fullmatch(value) else "is not a reverse-DNS label prefix"
    if key == "LAUNCHD_LABEL_PREFIX":
        expected = env.get("MINERU_LAUNCHD_PREFIX")
        if expected is not None:
            return "" if value == "%s." % expected else "is not MINERU_LAUNCHD_PREFIX followed by '.'"
        return "" if value.endswith(".") and SAFE_LAUNCHD_PREFIX.fullmatch(value[:-1]) else "is not a label prefix ending in '.'"
    if key == "GOG_ACCOUNT":
        return "" if SAFE_EMAIL.fullmatch(value) else "is not an email address"
    return "is not a key this engine renders"


def engine_env_problems(env: Any, mineru_home: Path) -> List[str]:
    """Problems with a settings.json `env` block, each naming its key ([] when it is the engine's own)."""
    if not isinstance(env, dict):
        return ["env is not an object"]
    problems = []  # type: List[str]
    for key in sorted(env):
        value = env[key]
        if key not in ENGINE_RENDERED_ENV_KEYS:
            problems.append("env key %s is not one this engine renders" % key)
        elif not isinstance(value, str):
            problems.append("env key %s is not a string" % key)
        else:
            problem = value_problem(key, value, env, mineru_home)
            if problem:
                problems.append("env key %s %s" % (key, problem))
    return problems
