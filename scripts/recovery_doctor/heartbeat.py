"""The KeepAlive sibling of the doctor: proof of life, clean-shutdown marker, daemon-crash watch.

Python 3.9 compatible. One small loop, every `HEARTBEAT_TICK_SECONDS`:
  - every 5 min: `cache/recovery/heartbeat` (bounds when the Mac died, and names the scheduled jobs
    that are unloaded, so a deliberate pause survives the reboot that reloads them),
  - every tick: is the chat daemon still the same process? A new pid after an ABNORMAL exit
    (anything but exit 0 or SIGTERM, which is how launchd stops it) is recorded in
    daemon-crash.json and the doctor is kickstarted,
  - every 10 min, when enabled: WIP snapshot refs, in a bounded child process,
  - ledger rotation.
On SIGTERM (logout, shutdown, bootout) it writes the clean-shutdown marker and exits 0.
"""

import logging
import os
import signal
import sys
import time
from typing import Any, Callable, Dict, List, Optional

from health_watchdog.subprocess_deadline import run_with_deadline
from recovery_doctor.catch_up_runner import load_scheduled_plists, unloaded_jobs
from recovery_doctor.evidence import (
    CLEAN_SHUTDOWN_FILE, DAEMON_CRASH_FILE, HEARTBEAT_FILE, HEARTBEAT_LOCK_FILE,
    preserve_previous_boot, read_boot_identity,
)
from recovery_doctor.files import exclusive_lock, write_json_atomic
from recovery_doctor.launchd_table import LaunchdRow, kickstart, process_age_seconds, read_launchctl_table
from recovery_doctor.settings import (
    DOCTOR_JOB_NAME, HEARTBEAT_INTERVAL_SECONDS, HEARTBEAT_TICK_SECONDS, LEDGER_ROTATE_BYTES,
    WIP_SNAPSHOT_DEADLINE_SECONDS, WIP_SNAPSHOT_INTERVAL_SECONDS, Settings,
)

logger = logging.getLogger("recovery_doctor")

NORMAL_EXIT_STATUSES = (0, -signal.SIGTERM)


class ShutdownRequested(Exception):
    """Raised out of the loop by the SIGTERM handler."""


class DaemonWatch:
    """Notices that the daemon was replaced after an abnormal exit."""

    def __init__(self, label: str, boot_id: str) -> None:
        self.label = label
        self.boot_id = boot_id
        self.pid = None  # type: Optional[int]
        self.started_ts = None  # type: Optional[float]

    def observe(self, row: Optional[LaunchdRow], now: float,
                age_of: Callable[[int], Optional[int]] = process_age_seconds) -> Optional[Dict[str, Any]]:
        """Feed one reading; returns the crash record when this reading reveals one."""
        if row is None or row.pid is None or row.pid == self.pid:
            return None  # unloaded, between processes, or unchanged: keep the last known pid
        age = age_of(row.pid)
        started_ts = now - age if age is not None else now
        previous_pid, previous_started = self.pid, self.started_ts
        self.pid, self.started_ts = row.pid, started_ts
        if previous_pid is None or row.last_exit_status in NORMAL_EXIT_STATUSES:
            return None
        return {"event_id": "%s:%d@%d" % (self.boot_id, row.pid, int(started_ts)), "boot_id": self.boot_id,
                "crashed_ts": started_ts, "life_started_ts": previous_started,
                "old_pid": previous_pid, "new_pid": row.pid, "last_exit_status": row.last_exit_status}


def write_beat(settings: Settings, boot_id: str, boot_ts: Optional[float], now: float, unloaded: List[str]) -> None:
    """One proof of life, under the same lock `preserve_previous_boot` takes."""
    with exclusive_lock(settings.recovery_dir / HEARTBEAT_LOCK_FILE, blocking=True):
        write_json_atomic(settings.recovery_dir / HEARTBEAT_FILE,
                          {"ts": now, "boot_id": boot_id, "boot_ts": boot_ts, "pid": os.getpid(),
                           "unloaded_jobs": unloaded})


def write_clean_marker(settings: Settings, boot_id: str, ts: Optional[float]) -> None:
    """Record (ts) or clear (None) the clean-shutdown marker of this boot."""
    write_json_atomic(settings.recovery_dir / CLEAN_SHUTDOWN_FILE, {"boot_id": boot_id, "ts": ts})


def rotate_ledger(settings: Settings) -> None:
    """Keep the hook ledger small: one previous generation."""
    try:
        if settings.ledger_file.stat().st_size > LEDGER_ROTATE_BYTES:
            os.replace(str(settings.ledger_file), str(settings.ledger_file) + ".1")
    except OSError:
        pass


def run_wip_snapshot_child() -> None:
    """Snapshots run in their own bounded process, so a hung git cannot stop the heartbeat."""
    outcome = run_with_deadline([sys.executable, "-m", "recovery_doctor", "wip-snapshot"],
                                WIP_SNAPSHOT_DEADLINE_SECONDS)
    if not outcome.succeeded:
        logger.warning("wip snapshot child: %s rc=%s", outcome.status, outcome.returncode)


def tick(settings: Settings, watch: DaemonWatch, now: float, table: Dict[str, LaunchdRow]) -> None:
    """The every-minute work: the daemon watch."""
    crash = watch.observe(table.get(settings.daemon_label), now)
    if crash is None:
        return
    logger.warning("daemon crash seen: %s", crash)
    write_json_atomic(settings.recovery_dir / DAEMON_CRASH_FILE, crash)
    outcome = kickstart(settings.full_label(DOCTOR_JOB_NAME))
    logger.info("doctor kickstart: %s rc=%s", outcome.status, outcome.returncode)


def run_heartbeat(settings: Settings) -> int:
    """The loop; returns 0 on a requested shutdown."""
    boot_id, boot_ts = read_boot_identity()
    if not boot_id:
        logger.error("no boot session id; exiting so launchd retries")
        return 1

    def on_shutdown(_signal_number: int, _frame: Any) -> None:
        raise ShutdownRequested()

    signal.signal(signal.SIGTERM, on_shutdown)
    signal.signal(signal.SIGINT, on_shutdown)
    try:
        preserve_previous_boot(settings.recovery_dir, boot_id)
        write_clean_marker(settings, boot_id, None)
        watch = DaemonWatch(settings.daemon_label, boot_id)
        next_beat = next_snapshot = 0.0
        unloaded = []  # type: List[str]
        while True:
            now = time.time()
            table = read_launchctl_table()
            seen = unloaded if table is None else unloaded_jobs(load_scheduled_plists(settings), table)
            # last case: the clock moved back
            if seen != unloaded or now >= next_beat or next_beat - now > HEARTBEAT_INTERVAL_SECONDS:
                unloaded = seen
                write_beat(settings, boot_id, boot_ts, now, unloaded)
                rotate_ledger(settings)
                next_beat = now + HEARTBEAT_INTERVAL_SECONDS
            try:
                tick(settings, watch, now, table or {})
            except ShutdownRequested:
                raise
            except Exception:  # noqa: BLE001 - one bad reading must not stop the proof of life
                logger.exception("heartbeat tick failed")
            if settings.wip_snapshots and (now >= next_snapshot or next_snapshot - now > WIP_SNAPSHOT_INTERVAL_SECONDS):
                next_snapshot = now + WIP_SNAPSHOT_INTERVAL_SECONDS
                run_wip_snapshot_child()
            time.sleep(HEARTBEAT_TICK_SECONDS)
    except ShutdownRequested:
        now = time.time()
        write_clean_marker(settings, boot_id, now)
        logger.info("SIGTERM: clean-shutdown marker written")
        return 0
