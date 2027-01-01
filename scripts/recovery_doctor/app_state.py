"""Foreground apps (a game, a desktop client): read their state file, bring them back, never spend.

Python 3.9 compatible. An app has one start command, typically a runner that holds its own lock
and verifies its own result. The doctor calls that one command and nothing else; whatever else
was going on (`report_only_flags`) is only reported.

State file shape (any key may be missing; written by the app's scripts or by
`python3 -m recovery_doctor app-state --app NAME --set key=value`):
  {"updated": "<ISO 8601 UTC>", "logged_in": true, "mode": "hunting", "<flag>": {"on": true, ...} | true}
"""

import datetime as dt
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from health_watchdog.subprocess_deadline import CommandOutcome, run_with_deadline
from recovery_doctor.files import read_json, write_json_atomic
from recovery_doctor.settings import APP_START_DEADLINE_SECONDS, QUICK_COMMAND_DEADLINE_SECONDS, AppSpec

LOCKF_BIN = "/usr/bin/lockf"
LOCKF_EXIT_BUSY = 75
ONLINE = "online"
STARTING = "still starting"
NOT_CONFIRMED = "start not confirmed"
SKIPPED_OFF = "was off before, left off"
SKIPPED_BUSY = "already being driven by another run"
WOULD_START = "would start"
HELD = "left alone"
FLAG_DETAIL_MAX_CHARS = 80


@dataclass
class AppResult:
    """One app after recovery; `flags` are things that were on and are only reported."""

    name: str
    state: str
    flags: List[str] = field(default_factory=list)


def flag_is_on(value: Any) -> bool:
    """`true` or `{"on": true, ...}`; anything else is off."""
    return value is True or (isinstance(value, dict) and value.get("on") is True)


def active_flags(spec: AppSpec, state: Dict[str, Any]) -> List[str]:
    """Report lines for the configured flags that were on."""
    lines = []  # type: List[str]
    for key, description in spec.report_only_flags.items():
        value = state.get(key)
        if not flag_is_on(value):
            continue
        details = ""
        if isinstance(value, dict):
            details = ", ".join(str(item) for name, item in sorted(value.items()) if name != "on")
        lines.append(description + (" (%s)" % details[:FLAG_DETAIL_MAX_CHARS] if details else ""))
    return lines


def should_start(spec: AppSpec, state: Dict[str, Any]) -> bool:
    """Start unless the state file says it was logged out; no state follows the config."""
    return state["logged_in"] is True if "logged_in" in state else spec.start_when_state_unknown


def newest_result_says_ok(spec: AppSpec, since_ts: float) -> Optional[bool]:
    """Exit code 0 in the last JSON line of the newest result file written since the start; None if none."""
    newest_path, newest_ts = None, since_ts  # type: Optional[Path], float
    for path in spec.result_files:
        try:
            written = path.stat().st_mtime
        except OSError:
            continue
        if written >= newest_ts:
            newest_path, newest_ts = path, written
    if newest_path is None:
        return None
    try:
        result = json.loads(newest_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1])
    except (OSError, ValueError, IndexError):
        return None
    return isinstance(result, dict) and result.get("exit_code") == 0


def lock_is_busy(lock_file: Optional[Path]) -> bool:
    """True when another run holds the app's lock (-k keeps the file)."""
    if lock_file is None or not lock_file.exists():
        return False
    outcome = run_with_deadline([LOCKF_BIN, "-k", "-s", "-t", "0", str(lock_file), "/usr/bin/true"],
                                QUICK_COMMAND_DEADLINE_SECONDS)
    return outcome.returncode == LOCKF_EXIT_BUSY


class AppStart:
    """Runs one app's start command in a thread, so a slow start never delays the report."""

    def __init__(self, spec: AppSpec, dry_run: bool, now_ts: float,
                 run: Callable[[List[str], float], CommandOutcome] = run_with_deadline, held: bool = False) -> None:
        self.spec = spec
        self.now_ts = now_ts
        self.run = run
        self.outcome = None  # type: Optional[CommandOutcome]
        self.thread = None  # type: Optional[threading.Thread]
        state = read_json(spec.state_file) if spec.state_file else {}
        self.flags = active_flags(spec, state)
        self.skipped = ""
        if not should_start(spec, state):
            self.skipped = SKIPPED_OFF
        elif held:
            self.skipped = HELD
        elif dry_run:
            self.skipped = WOULD_START
        elif lock_is_busy(spec.lock_file):
            self.skipped = SKIPPED_BUSY
        else:
            self.thread = threading.Thread(target=self.execute, name="app-start")
            self.thread.start()

    def execute(self) -> None:
        """Thread body: the one start command, under a deadline."""
        self.outcome = self.run(self.spec.start_command, APP_START_DEADLINE_SECONDS)

    def result(self, wait_seconds: float) -> AppResult:
        """State after waiting at most `wait_seconds` more."""
        if self.thread is None:
            return AppResult(self.spec.name, self.skipped, self.flags)
        self.thread.join(wait_seconds)
        if self.thread.is_alive():
            return AppResult(self.spec.name, STARTING, self.flags)
        confirmed = self.outcome is not None and self.outcome.succeeded
        if self.spec.result_files:
            confirmed = newest_result_says_ok(self.spec, self.now_ts) is True
        return AppResult(self.spec.name, ONLINE if confirmed else NOT_CONFIRMED, self.flags)


def set_state_value(state_file: Path, key: str, raw_value: str) -> None:
    """Merge one key into the state file (value parsed as JSON, else kept as text)."""
    try:
        value = json.loads(raw_value)
    except ValueError:
        value = raw_value
    state = read_json(state_file)
    state[key] = value
    state["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_json_atomic(state_file, state)
