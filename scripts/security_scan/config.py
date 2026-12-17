"""Paths, deadlines, limits, and closed constant sets for the security scan.

Python 3.9 compatible (launchd runs this under /usr/bin/python3): no `X | None`,
no `match`, typing.Optional/List/Dict in annotations, stdlib only.

- Every path derives from MINERU_HOME / HOME / env vars; the package carries no
  per-install literals (the engine leak gates scan this directory).
- Machine-specific choices (project roots, walk depth) come from the optional
  `$MINERU_HOME/config/security-scan.json`, never from this file.
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Tuple

from security_scan.removable_volumes import is_on_removable_volume

HOME = Path.home()
MINERU_HOME = Path(os.environ.get("MINERU_HOME", str(HOME / ".mineru")))
JOB_NAME = "security-scan"

# Workspace-relative layout (see workspace_files.WorkspacePaths for the resolved paths).
SECURITY_DIR_NAME = "security"
BASELINE_FILE_NAME = "baseline.json"
INDICATORS_FILE_NAME = "indicators.json"
FAQ_FILE_NAME = "SECURITY-FAQ.md"
APPROVALS_LOG_FILE_NAME = "approvals.log"
PRIVATE_CONFIG_RELATIVE_PATH = Path("config") / "security-scan.json"

SNAPSHOT_NAME_PREFIX = "security-snapshot__date="
RAW_NAME_PREFIX = "security-scan-raw__date="
RETAINED_SNAPSHOT_COUNT = 30
RETAINED_RAW_REPORT_COUNT = 30
SCHEMA_VERSION = 1


def default_engine_root() -> Path:
    """Engine tree holding the seed templates: env override, this checkout, then the workspace link."""
    override = os.environ.get("MINERU_ENGINE_ROOT", "").strip()
    if override:
        return Path(os.path.expanduser(override)).resolve()
    checkout_engine = Path(__file__).resolve().parents[2] / "engine"
    if checkout_engine.is_dir():
        return checkout_engine
    return MINERU_HOME / "engine"


ENGINE_ROOT = default_engine_root()
FAQ_TEMPLATE = ENGINE_ROOT / "security" / "SECURITY-FAQ.md.template"
INDICATORS_TEMPLATE = ENGINE_ROOT / "security" / "indicators.json.template"

# Deadlines (seconds). Each collector runs in its own thread under COLLECTOR_DEADLINE
# (or its override); each child process under its own, shorter deadline.
QUICK_COMMAND_DEADLINE_SECONDS = 10
CODESIGN_DEADLINE_SECONDS = 8
FILE_READ_DEADLINE_SECONDS = 5
SQLITE_DEADLINE_SECONDS = 10
UNIFIED_LOG_DEADLINE_SECONDS = 60
COLLECTOR_DEADLINE_SECONDS = 60
COLLECTOR_DEADLINE_OVERRIDES_SECONDS = {
    "auth_events": 90,
    "installed_software": 120,
    "agent_configuration": 90,
}  # type: Dict[str, int]
PROJECT_TREE_DEADLINE_SECONDS = 90
# Whole-scan budget: every step's deadline is cut to what is left of it, and steps that
# get nothing are skipped as collector errors, so a partial report is always written.
# Budget + reserve must stay below the trigger's SECURITY_SCAN_STEP_TIMEOUT_SECONDS (600).
SCAN_TOTAL_BUDGET_SECONDS = 480
SCAN_REPORT_RESERVE_SECONDS = 30
EXPOSURE_CONNECT_TIMEOUT_SECONDS = 0.5

# Bounds on what the scan reads.
MAX_HASHED_FILE_BYTES = 4 * 1024 * 1024
MAX_TEXT_READ_BYTES = 512 * 1024
MAX_FILES_PER_HASHED_TREE = 400
MAX_STORED_COMMAND_CHARS = 300
MAX_SAMPLE_LINES = 5
# A `.github/setup.js` this large is the AI Hulud loader's shape (~7 MB).
LARGE_SETUP_JS_BYTES = 1024 * 1024

# Project-root walk (agent config, git remotes, venv .pth files, .env files).
DEFAULT_PROJECT_WALK_MAX_DEPTH = 5
PRUNED_DIRECTORY_NAMES = frozenset({
    "node_modules", ".git", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache",
    ".venv", "venv", "env", ".next", "dist", "build", "target", ".cache", "site-packages",
})
# Agent worktrees are checkouts of a repo already walked; they come and go daily.
PRUNED_DIRECTORY_PATHS_SUFFIXES = ((".claude", "worktrees"), (".worktrees",))
VENV_DIRECTORY_NAMES = frozenset({".venv", "venv", "env", ".tox"})

# Bind-scope classification.
TAILNET_IPV4_NETWORK = "100.64.0.0/10"
TAILNET_IPV6_NETWORK = "fd7a:115c:a1e0::/48"
# Ports this high are handed out by the kernel; identity uses "ephemeral" instead.
EPHEMERAL_PORT_FLOOR = 49152

# Remote-access ports checked by the SSH collector (service name -> port).
REMOTE_ACCESS_PORTS = {
    "ssh": 22,
    "screen_sharing": 5900,
    "file_sharing_smb": 445,
    "file_sharing_afp": 548,
    "remote_apple_events": 3031,
    "printer_sharing_cups": 631,
}  # type: Dict[str, int]

# Remote-access and developer services that must not listen on a LAN/all-interfaces address
# (loopback and tailnet-only binds are fine). A listener here is a `high` rule violation.
EXPOSED_SERVICE_PORTS = {
    22: "ssh",
    445: "smb file sharing",
    548: "afp file sharing",
    631: "cups printer sharing",
    3000: "dev server",
    3283: "apple remote desktop",
    3306: "mysql",
    5173: "vite dev server",
    5432: "postgres",
    5555: "adb",
    5900: "vnc / screen sharing",
    6379: "redis",
    8000: "dev server",
    8080: "dev server",
    8888: "jupyter",
    9200: "elasticsearch",
    9229: "node inspector",
    2375: "docker api",
    2376: "docker api (tls)",
    11434: "ollama api",
    27017: "mongodb",
}  # type: Dict[int, str]

# Apple daemons: not inventoried by the observational network collectors when BOTH the
# resolved path is under these prefixes AND codesign says Apple platform binary (they come
# and go all day). Anything else found here is reported `high`. Command-line tools such as
# /usr/bin/curl or python3 are deliberately NOT listed.
SIP_PROTECTED_DAEMON_PREFIXES = ("/System/", "/usr/libexec/")

# Executables running from these locations are rule violations.
SUSPICIOUS_EXECUTABLE_PREFIXES = (
    "/tmp/", "/private/tmp/", "/private/var/tmp/", "/var/tmp/", "/Users/Shared/",
    str(HOME / "Downloads") + "/",
)

TAILSCALE_BINARY_CANDIDATES = (
    "/Applications/Tailscale.app/Contents/MacOS/Tailscale",
    "/opt/homebrew/bin/tailscale",
    "/usr/local/bin/tailscale",
)
HOMEBREW_PREFIXES = ("/opt/homebrew", "/usr/local")

# Credential files: presence and mode only, never contents.
CREDENTIAL_FILE_PATHS = (
    HOME / ".claude" / ".credentials.json",
    HOME / ".claude.json",
    HOME / ".codex" / "auth.json",
    HOME / ".config" / "gh" / "hosts.yml",
    HOME / ".netrc",
    HOME / ".aws" / "credentials",
    HOME / ".npmrc",
    HOME / ".pypirc",
    HOME / ".docker" / "config.json",
)
GROUP_OR_WORLD_READ_BITS = 0o044


def load_private_config(path: Path) -> Tuple[Dict[str, Any], str]:
    """(values, error) from the optional per-install JSON; a missing file is ({}, "")."""
    if not path.exists():
        return {}, ""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError) as load_error:
        return {}, "%s: %s" % (path, load_error)
    if not isinstance(loaded, dict):
        return {}, "%s: top level must be a JSON object" % path
    return loaded, ""


def resolve_project_roots(private_values: Dict[str, Any], mineru_home: Path) -> List[Path]:
    """Roots to walk: env `MINERU_SECURITY_SCAN_ROOTS` (path-separated), config, or the defaults.

    Args:
        private_values: the parsed per-install config (may be empty).
        mineru_home: the workspace, one of the default roots.
    Returns:
        Root directories in order.

    - Defaults are `~/Developer` and MINERU_HOME; missing roots are dropped by the walker.
    - Duplicates (after resolving symlinks) are removed, order kept.
    - A root on a removable volume is kept unresolved and never stat'ed here; the walker skips it
      with a note.
    """
    env_roots = os.environ.get("MINERU_SECURITY_SCAN_ROOTS", "").strip()
    if env_roots:
        raw_roots = [part for part in env_roots.split(os.pathsep) if part]
    elif private_values.get("project_roots"):
        raw_roots = [str(root) for root in list(private_values["project_roots"])]
    else:
        raw_roots = [str(HOME / "Developer"), str(mineru_home)]
    roots = []  # type: List[Path]
    seen = set()  # type: set
    for raw_root in raw_roots:
        root = Path(os.path.expanduser(raw_root))
        if is_on_removable_volume(root):
            key = str(root)
        else:
            key = str(root.resolve()) if root.exists() else str(root)
        if key not in seen:
            seen.add(key)
            roots.append(root)
    return roots

