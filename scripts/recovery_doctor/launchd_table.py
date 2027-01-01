"""`launchctl list` as data: pid and last exit status per label, plus bounded kickstarts.

Python 3.9 compatible. `launchctl list` prints "<pid|->\t<status>\t<label>"; the status of a
process ended by a signal is the negative signal number (-15 = SIGTERM, -9 = SIGKILL).
"""

import os
from dataclasses import dataclass
from typing import Dict, Optional

from health_watchdog.process_table import LAUNCHCTL_LIST_ARGV, parse_etime
from health_watchdog.subprocess_deadline import CommandOutcome, run_with_deadline
from recovery_doctor.settings import KICKSTART_DEADLINE_SECONDS, QUICK_COMMAND_DEADLINE_SECONDS

LAUNCHCTL_BIN = "/bin/launchctl"
PS_BIN = "/bin/ps"


@dataclass
class LaunchdRow:
    """One loaded label: its running pid (None when idle) and the last exit status."""

    pid: Optional[int]
    last_exit_status: int


def parse_launchctl_table(text: str) -> Dict[str, LaunchdRow]:
    """label -> row; header and malformed lines are skipped."""
    rows = {}  # type: Dict[str, LaunchdRow]
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) != 3:
            continue
        try:
            status = int(fields[1])
        except ValueError:
            continue
        rows[fields[2]] = LaunchdRow(int(fields[0]) if fields[0].isdigit() else None, status)
    return rows


def read_launchctl_table() -> Optional[Dict[str, LaunchdRow]]:
    """Every loaded label, or None when launchctl failed (callers must not read that as "not loaded")."""
    outcome = run_with_deadline(LAUNCHCTL_LIST_ARGV, QUICK_COMMAND_DEADLINE_SECONDS)
    return parse_launchctl_table(outcome.stdout) if outcome.succeeded else None


def kickstart(label: str, kill_first: bool = False) -> CommandOutcome:
    """Start a loaded job now (a running one is left alone unless `kill_first`)."""
    flags = ["-k"] if kill_first else []
    return run_with_deadline([LAUNCHCTL_BIN, "kickstart"] + flags + ["gui/%d/%s" % (os.getuid(), label)],
                             KICKSTART_DEADLINE_SECONDS)


def process_age_seconds(pid: int) -> Optional[int]:
    """Wall-clock age of a pid from `ps`, or None when it is gone."""
    outcome = run_with_deadline([PS_BIN, "-o", "etime=", "-p", str(pid)], QUICK_COMMAND_DEADLINE_SECONDS)
    try:
        return parse_etime(outcome.stdout.strip()) if outcome.succeeded and outcome.stdout.strip() else None
    except ValueError:
        return None
