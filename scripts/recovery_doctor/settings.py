"""Paths, limits, and the per-install config of the recovery doctor.

Python 3.9 compatible (launchd runs this under /usr/bin/python3): no `X | None`, no
`match`, typing.Optional/List/Dict in annotations. Stdlib only.

- Everything an install can differ in comes from `$MINERU_HOME/config/recovery-doctor.json`
  (starter: engine/config/recovery-doctor.example.json). With no file the doctor still
  classifies and reports; every action is opt-in.
- A malformed entry is dropped and named in `Settings.config_errors`; it never turns into an action.
"""

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DOCTOR_JOB_NAME = "recovery-doctor"
HEARTBEAT_JOB_NAME = "recovery-heartbeat"

# Heartbeat process cadence (seconds).
HEARTBEAT_TICK_SECONDS = 60
HEARTBEAT_INTERVAL_SECONDS = 300
WIP_SNAPSHOT_INTERVAL_SECONDS = 600
WIP_SNAPSHOT_DEADLINE_SECONDS = 480
LEDGER_ROTATE_BYTES = 2_000_000

# Nothing useful can be sent, asked, or caught up offline: wait this much longer before the report.
NETWORK_EXTRA_WAIT_SECONDS = 2700
MODEL_API_HOST = "api.anthropic.com"

# Preconditions: poll until everything is ready or the budget is gone.
PRECONDITION_BUDGET_SECONDS = 600
PRECONDITION_POLL_SECONDS = 15

QUICK_COMMAND_DEADLINE_SECONDS = 10
TAILSCALE_UP_DEADLINE_SECONDS = 45
KICKSTART_DEADLINE_SECONDS = 30
HTTP_PROBE_TIMEOUT_SECONDS = 5
SERVICE_PROBE_ATTEMPTS = 6
SERVICE_PROBE_INTERVAL_SECONDS = 10
GIT_COMMAND_DEADLINE_SECONDS = 30
GIT_FSCK_DEADLINE_SECONDS = 60
GIT_FSCK_TOTAL_BUDGET_SECONDS = 240
DELIVER_DEADLINE_SECONDS = 60
APP_START_DEADLINE_SECONDS = 2700
APP_REPORT_WAIT_SECONDS = 420

# Catch-up: below the health watchdog's 3 h hung-job ceiling, so the doctor is never killed mid-run.
CATCH_UP_TOTAL_BUDGET_SECONDS = 9000
CATCH_UP_DEFAULT_JOB_SECONDS = 3600
CATCH_UP_JOB_GRACE_SECONDS = 120
CATCH_UP_POLL_SECONDS = 5
CATCH_UP_MAX_DATES = 3
# A job due again this soon is left to its own schedule.
CATCH_UP_NEXT_FIRE_MARGIN_SECONDS = 1800
# How far before the last sign of life a job may have started and still been cut off.
INTERRUPTED_JOB_LOOKBACK_SECONDS = 3 * 3600

INTERRUPTED_WORK_WINDOW_SECONDS = 24 * 3600
# A crash-looping daemon gets one recovery per cooldown, not one per respawn.
DAEMON_CRASH_COOLDOWN_SECONDS = 1800
# The wait doubles with every handled crash, so a turn that crashes the daemon cannot repeat all night.
DAEMON_CRASH_COOLDOWN_MAX_SECONDS = 12 * 3600
DAEMON_CRASH_QUIET_RESET_SECONDS = 24 * 3600

WIP_REFS_KEPT = 12
WIP_MAX_FILE_BYTES = 20_000_000
WIP_MAX_TOTAL_BYTES = 100_000_000
# Pruned snapshots stay in the object store until git gc drops them (two weeks): more new data than
# this is stored once an hour, and nothing is stored on a nearly full disk.
WIP_LARGE_BYTES = 10_000_000
WIP_LARGE_INTERVAL_SECONDS = 3600
WIP_MIN_FREE_BYTES = 50_000_000_000
# A copy in the object store outlives the file, so files that look like secrets are left out.
WIP_SECRET_NAME = re.compile(
    r"^(\.env(?!\.(example|sample|template)$)(\..*)?|\.netrc|id_(rsa|dsa|ecdsa|ed25519)"
    r"|.*\.(pem|key|p12|pfx|keychain-db)|(client_secret|credentials|service[-_]account).*\.json)$", re.IGNORECASE)

NO_AUTO_RESUME_MARKER = "[no-auto-resume]"
PANIC_REPORTS_DIR = Path("/Library/Logs/DiagnosticReports")

WINDOW_ALWAYS = "always"
WINDOW_BEFORE = "before"
WINDOW_WITHIN_HOURS = "within_hours"
CLOCK_PATTERN = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

# Jobs the engine ships that send to someone else or delete. No config can allow them.
NEVER_CATCH_UP_SUFFIXES = ("daily-transactions", "financial-checkup", "cleanup-retention")
# Text that marks a job as sending to someone else or deleting; an allowlisted job whose script
# or instruction file matches is refused (the allowlist can be wrong, the script is the truth).
REFUSAL_PATTERNS = (
    (r"--imessage\b|--imessage-keychain\b|\bimsg\s+send\b", "it texts someone"),
    (r"\bgmail\s+(?:drafts\s+)?send\b|mcp__\w*(?:send_message|reply|forward)\b", "it sends email"),
    (r"--delete-mode\b|\bgmail\s+batch\s+delete\b|\bfind\b[^\n]*\s-delete\b", "it deletes"),
)
# The same idea for subagents: one that already used a send tool is reported, not auto-resumed.
OUTBOUND_TOOL_PATTERNS = (
    r"\bimsg\s+send\b",
    r"\bgmail\s+(?:drafts\s+)?send\b",
    r"\bgmail\s+batch\s+delete\b",
    r"--imessage\b|--imessage-keychain\b|\bmylo-send\b",
    r"\baction[\"']?\s*[=:]\s*[\"']?(?:act|upload|evaluate)\b",  # the browser CLI: a click can submit or buy
    r"\bcurl\b(?=[^\n]*\s(?:-X\s*|--request[ =])(?:POST|PUT|PATCH|DELETE)\b)(?![^\n]*//(?:127\.0\.0\.1|localhost)\b)",
    r"\bapplication\b\W{1,4}(?:Messages|Mail)\b",
    r"\bgh\s+(?:issue|pr|release|gist)\s+(?:create|comment|edit|close|merge|delete|upload)\b",
)
OUTBOUND_TOOL_NAMES = (
    r"^mcp__.*(?:send|reply|forward|respond|purchase|checkout|post_message|schedule|share|submit|upload|create_event"
    r"|update_event|delete|trash|click|fill|press_key|_type$)",
)


@dataclass
class ServiceSpec:
    """A KeepAlive launchd service the doctor probes and may kickstart once per boot."""

    label: str
    name: str
    url: str = ""
    restart_if_unresponsive: bool = False


@dataclass
class CatchUpRule:
    """One allowlisted job: when a late run is still useful, and whether it takes the missed date."""

    label: str
    window: str = WINDOW_ALWAYS
    window_value: str = ""
    pass_missed_date: bool = False


@dataclass
class AppSpec:
    """A foreground app the doctor brings back (state file in, one start command out)."""

    name: str
    start_command: List[str]
    state_file: Optional[Path] = None
    result_files: List[Path] = field(default_factory=list)
    lock_file: Optional[Path] = None
    start_when_state_unknown: bool = True
    report_only_flags: Dict[str, str] = field(default_factory=dict)


@dataclass
class Settings:
    """Everything the doctor needs to know about this install; paths are injectable for tests."""

    home: Path
    launchd_prefix: str = "com.mineru"
    launch_agents_dir: Path = Path.home() / "Library" / "LaunchAgents"
    inject_queue_dir: Path = Path()
    claude_projects_dir: Path = Path.home() / ".claude" / "projects"
    panic_dir: Path = PANIC_REPORTS_DIR
    report_dir: Path = Path()
    owner_name: str = "the operator"
    daemon_label: str = ""
    main_session_state_file: Path = Path()
    services: List[ServiceSpec] = field(default_factory=list)
    catch_up: List[CatchUpRule] = field(default_factory=list)
    report_only_reasons: Dict[str, str] = field(default_factory=dict)
    scheduled_label_prefixes: Tuple[str, ...] = ()
    extra_plist_dirs: Tuple[Path, ...] = ()
    apps: List[AppSpec] = field(default_factory=list)
    tailscale_bin: str = ""
    bring_up_tailscale: bool = False
    required_volumes: Tuple[str, ...] = ()
    network_probe_host: str = ""
    worktree_roots: Tuple[Path, ...] = ()
    wip_snapshots: bool = False
    not_restarted_notes: Tuple[str, ...] = ()
    config_errors: List[str] = field(default_factory=list)

    @property
    def recovery_dir(self) -> Path:
        """Where every state file of the doctor lives."""
        return self.home / "cache" / "recovery"

    @property
    def log_dir(self) -> Path:
        """Rotating logs of both jobs."""
        return self.home / "logs" / DOCTOR_JOB_NAME

    @property
    def ledger_file(self) -> Path:
        """Append-only subagent ledger written by the Claude Code hooks."""
        return self.recovery_dir / "subagents.jsonl"

    def full_label(self, label_or_suffix: str) -> str:
        """`morning-brief` -> `<prefix>.morning-brief`; anything with a dot is already a full label."""
        return label_or_suffix if "." in label_or_suffix else "%s.%s" % (self.launchd_prefix, label_or_suffix)


def resolve_path(text: str, home: Path) -> Path:
    """Absolute, `~/`-relative, or workspace-relative path."""
    expanded = os.path.expanduser(str(text))
    return Path(expanded) if os.path.isabs(expanded) else home / expanded


def is_text_list(value: Any) -> bool:
    """True for a list of non-empty strings."""
    return isinstance(value, list) and all(isinstance(item, str) and item for item in value)


def parse_service(raw: Any, settings: Settings) -> ServiceSpec:
    """One `services` entry; raises ValueError when unusable."""
    if not isinstance(raw, dict) or not isinstance(raw.get("label"), str) or not raw["label"]:
        raise ValueError("needs a label")
    url = raw.get("url", "")
    if not isinstance(url, str) or (url and not re.match(r"^http://(127\.0\.0\.1|localhost):\d+(/|$)", url)):
        raise ValueError("url must be http://127.0.0.1:<port>/...")
    label = settings.full_label(raw["label"])
    return ServiceSpec(label=label, name=str(raw.get("name") or label), url=url,
                       restart_if_unresponsive=raw.get("restart_if_unresponsive") is True)


def parse_catch_up(raw: Any, settings: Settings) -> CatchUpRule:
    """One `catch_up` entry; raises ValueError when unusable or on the never list."""
    if not isinstance(raw, dict) or not isinstance(raw.get("label"), str) or not raw["label"]:
        raise ValueError("needs a label")
    label = settings.full_label(raw["label"])
    if label.rsplit(".", 1)[-1] in NEVER_CATCH_UP_SUFFIXES:
        raise ValueError("%s sends to someone else or deletes; it is never caught up" % label)
    if "before" in raw and "within_hours" in raw:
        raise ValueError("use before or within_hours, not both")
    rule = CatchUpRule(label=label, pass_missed_date=raw.get("pass_missed_date") is True)
    if "before" in raw:
        if not isinstance(raw["before"], str) or not CLOCK_PATTERN.match(raw["before"]):
            raise ValueError("before must be HH:MM")
        rule.window, rule.window_value = WINDOW_BEFORE, raw["before"]
    elif "within_hours" in raw:
        hours = raw["within_hours"]
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or hours <= 0:
            raise ValueError("within_hours must be a positive number")
        rule.window, rule.window_value = WINDOW_WITHIN_HOURS, str(hours)
    unknown = set(raw) - {"label", "before", "within_hours", "pass_missed_date", "why"}
    if unknown:  # a misspelled window must not widen into "always"
        raise ValueError("unknown key(s): %s" % ", ".join(sorted(unknown)))
    return rule


def parse_app(raw: Any, settings: Settings) -> AppSpec:
    """One `apps` entry; raises ValueError when unusable."""
    if not isinstance(raw, dict) or not isinstance(raw.get("name"), str) or not raw["name"]:
        raise ValueError("needs a name")
    if not is_text_list(raw.get("start_command")) or not raw["start_command"]:
        raise ValueError("start_command must be a list of strings")
    command = [str(resolve_path(raw["start_command"][0], settings.home))] + raw["start_command"][1:]
    flags = raw.get("report_only_flags", {})
    if not isinstance(flags, dict):
        raise ValueError("report_only_flags must be an object")
    if not is_text_list(raw.get("result_files", [])):
        raise ValueError("result_files must be a list of strings")
    return AppSpec(
        name=raw["name"], start_command=command,
        state_file=resolve_path(raw["state_file"], settings.home) if raw.get("state_file") else None,
        result_files=[resolve_path(item, settings.home) for item in raw.get("result_files", [])],
        lock_file=resolve_path(raw["lock_file"], settings.home) if raw.get("lock_file") else None,
        start_when_state_unknown=raw.get("start_when_state_unknown", True) is True,
        report_only_flags={str(key): str(value) for key, value in flags.items()},
    )


def parse_each(raw: Dict[str, Any], key: str, parser: Any, settings: Settings) -> List[Any]:
    """Parse a list-valued key entry by entry; a bad entry is dropped and named in config_errors."""
    entries = raw.get(key, [])
    if not isinstance(entries, list):
        settings.config_errors.append("%s must be a list" % key)
        return []
    parsed = []  # type: List[Any]
    for index, entry in enumerate(entries):
        try:
            parsed.append(parser(entry, settings))
        except (ValueError, TypeError) as entry_error:
            settings.config_errors.append("%s[%d]: %s" % (key, index, entry_error))
    return parsed


def text_tuple(raw: Dict[str, Any], key: str, settings: Settings) -> Tuple[str, ...]:
    """A list-of-strings key as a tuple; wrong shapes are an error and read as empty."""
    value = raw.get(key, [])
    if not is_text_list(value):
        settings.config_errors.append("%s must be a list of strings" % key)
        return ()
    return tuple(value)


def read_config_file(path: Path) -> Tuple[Dict[str, Any], str]:
    """(values, error); a missing file is ({}, "")."""
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError) as load_error:
        return {}, "%s: %s" % (path.name, load_error)
    return (loaded, "") if isinstance(loaded, dict) else ({}, "%s: top level must be an object" % path.name)


def load_settings(environ: Optional[Dict[str, str]] = None) -> Settings:
    """Settings from the environment plus the per-install JSON file."""
    env = dict(os.environ) if environ is None else environ
    user_home = Path(env.get("HOME", str(Path.home())))
    home = Path(env.get("MINERU_HOME") or str(user_home / ".mineru"))
    raw, read_error = read_config_file(Path(
        env.get("MINERU_RECOVERY_DOCTOR_CONFIG") or str(home / "config" / (DOCTOR_JOB_NAME + ".json"))))
    settings = Settings(home=home, launchd_prefix=env.get("MINERU_LAUNCHD_PREFIX") or "com.mineru")
    if read_error:
        settings.config_errors.append(read_error)
    settings.launch_agents_dir = user_home / "Library" / "LaunchAgents"
    settings.inject_queue_dir = home / "cache" / "inject-queue"
    if env.get("MINERU_INJECT_QUEUE_DIR"):
        # A rehearsal with its own MINERU_HOME inherits the live install's queue from the shell; its
        # made-up outage must never start a turn there.
        queue_dir = Path(env["MINERU_INJECT_QUEUE_DIR"])
        if home in queue_dir.parents:
            settings.inject_queue_dir = queue_dir
        else:
            settings.config_errors.append("MINERU_INJECT_QUEUE_DIR is outside MINERU_HOME; ignored")
    settings.claude_projects_dir = Path(env.get("CLAUDE_CONFIG_DIR") or str(user_home / ".claude")) / "projects"
    settings.owner_name = str(raw.get("owner_name") or settings.owner_name)
    settings.report_dir = resolve_path(str(raw.get("report_dir") or "briefs_recovery"), home)
    settings.daemon_label = settings.full_label(str(raw.get("daemon_label") or "telegram-daemon"))
    settings.main_session_state_file = resolve_path(
        str(raw.get("main_session_state_file") or "cache/telegram-daemon-state.json"), home)
    settings.services = parse_each(raw, "services", parse_service, settings)
    settings.catch_up = parse_each(raw, "catch_up", parse_catch_up, settings)
    settings.apps = parse_each(raw, "apps", parse_app, settings)
    reasons = raw.get("report_only_reasons", {})
    if isinstance(reasons, dict):
        settings.report_only_reasons = {settings.full_label(str(k)): str(v) for k, v in reasons.items()}
    else:
        settings.config_errors.append("report_only_reasons must be an object")
    settings.scheduled_label_prefixes = (settings.launchd_prefix,) + text_tuple(
        raw, "extra_scheduled_label_prefixes", settings)
    settings.extra_plist_dirs = tuple(
        resolve_path(item, home) for item in text_tuple(raw, "extra_plist_dirs", settings))
    settings.tailscale_bin = str(raw.get("tailscale_bin") or "")
    settings.bring_up_tailscale = raw.get("bring_up_tailscale") is True
    settings.required_volumes = text_tuple(raw, "required_volumes", settings)
    settings.network_probe_host = str(raw.get("network_probe_host", "api.telegram.org") or "")
    settings.worktree_roots = tuple(
        resolve_path(item, home) for item in text_tuple(raw, "worktree_roots", settings))
    settings.wip_snapshots = raw.get("wip_snapshots") is True
    settings.not_restarted_notes = text_tuple(raw, "not_restarted_notes", settings)
    return settings
