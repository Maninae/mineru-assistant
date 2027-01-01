"""Read-only collection of the boot and crash evidence (see classification.py for the verdict).

Python 3.9 compatible. Every command is bounded; nothing here needs admin rights.

- Identity of a boot is `kern.bootsessionuuid` (a clock correction can shift `kern.boottime`).
- Clean or not comes from wtmp: `last -y shutdown reboot` lists newest first, and a clean restart
  has a "shutdown time" line directly below its "reboot time" line.
- The heartbeat file may already belong to the new boot when the doctor reads it, so
  `preserve_previous_boot` (called by the doctor AND the heartbeat process, same lock, idempotent)
  copies the old boot's last beat to previous-boot.json before anyone overwrites it.
"""

import datetime as dt
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from health_watchdog.subprocess_deadline import run_with_deadline
from recovery_doctor.classification import MARKER_TO_BOOT_MAX_SECONDS, DaemonCrash, Evidence
from recovery_doctor.files import exclusive_lock, read_json, write_json_atomic
from recovery_doctor.settings import QUICK_COMMAND_DEADLINE_SECONDS, Settings

SYSCTL_BIN = "/usr/sbin/sysctl"
LAST_BIN = "/usr/bin/last"
BOOTTIME_PATTERN = re.compile(r"\bsec = (\d+)")
WTMP_PATTERN = re.compile(r"^(reboot|shutdown) time\s+\w{3} (\w{3})\s+(\d{1,2}) (\d{4}) (\d{2}:\d{2})")
WTMP_BOOT_TOLERANCE_SECONDS = 600
WATCHDOG_LINE_PATTERN = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")
LOG_TAIL_BYTES = 400_000
# A panic report is written during the NEXT boot, so look a little past it.
PANIC_AFTER_BOOT_SECONDS = 3600

HEARTBEAT_FILE = "heartbeat"
PREVIOUS_BOOT_FILE = "previous-boot.json"
CLEAN_SHUTDOWN_FILE = "clean-shutdown"
DAEMON_CRASH_FILE = "daemon-crash.json"
LAST_BOOT_FILE = "last-boot.json"
HEARTBEAT_LOCK_FILE = "heartbeat.lock"


def number(value: Any) -> Optional[float]:
    """A JSON number as float; None for anything else (bools included)."""
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def read_boot_identity() -> Tuple[str, Optional[float]]:
    """(boot session uuid, boot timestamp); ("", None) parts when sysctl fails."""
    uuid = run_with_deadline([SYSCTL_BIN, "-n", "kern.bootsessionuuid"], QUICK_COMMAND_DEADLINE_SECONDS)
    boottime = run_with_deadline([SYSCTL_BIN, "-n", "kern.boottime"], QUICK_COMMAND_DEADLINE_SECONDS)
    match = BOOTTIME_PATTERN.search(boottime.stdout)
    return uuid.stdout.strip(), float(match.group(1)) if match else None


def parse_wtmp(text: str) -> List[Tuple[str, float]]:
    """[("reboot"|"shutdown", timestamp)] newest first, from `last -y shutdown reboot`."""
    records = []  # type: List[Tuple[str, float]]
    for line in text.splitlines():
        match = WTMP_PATTERN.match(line)
        if not match:
            continue
        try:
            when = dt.datetime.strptime(" ".join(match.groups()[1:]), "%b %d %Y %H:%M")
        except ValueError:
            continue
        records.append((match.group(1), when.timestamp()))
    return records


def previous_shutdown_was_clean(records: List[Tuple[str, float]], boot_ts: float) -> Optional[bool]:
    """True/False from the record just older than this boot's; None when this boot is not listed."""
    for index, (kind, when) in enumerate(records):
        if kind == "reboot" and abs(when - boot_ts) <= WTMP_BOOT_TOLERANCE_SECONDS:
            if index + 1 >= len(records):
                return None
            return records[index + 1][0] == "shutdown"
    return None


def shutdown_before(records: List[Tuple[str, float]], boot_ts: float) -> Optional[float]:
    """When the clean shutdown right before this boot happened (None when there was none)."""
    for index, (kind, when) in enumerate(records[:-1]):
        if kind == "reboot" and abs(when - boot_ts) <= WTMP_BOOT_TOLERANCE_SECONDS:
            older_kind, older_ts = records[index + 1]
            return older_ts if older_kind == "shutdown" else None
    return None


def judge_heartbeat_stop(evidence: Evidence, shutdown_ts: Optional[float]) -> None:
    """A SIGTERM marker with no shutdown right after it means the job was unloaded by hand."""
    marker_ts = evidence.clean_marker_ts
    evidence.heartbeat_stopped = marker_ts is not None and evidence.clean_shutdown is not None and (
        shutdown_ts is None or shutdown_ts - marker_ts > MARKER_TO_BOOT_MAX_SECONDS)


def newest_panic_files(panic_dir: Path, after_ts: float, boot_ts: float) -> List[str]:
    """Panic report names written between the last sign of life and an hour after the boot."""
    found = []  # type: List[str]
    try:
        entries = list(panic_dir.iterdir())
    except OSError:
        return found
    for path in entries:
        if not (path.suffix == ".panic" or path.name.startswith("panic-")):
            continue
        try:
            written = path.stat().st_mtime
        except OSError:
            continue
        if after_ts <= written <= boot_ts + PANIC_AFTER_BOOT_SECONDS:
            found.append(path.name)
    return sorted(found)


def last_logged_ts_before(log_file: Path, before_ts: float) -> Optional[float]:
    """Newest `[YYYY-MM-DD HH:MM:SS]` line older than `before_ts` in the log's tail."""
    try:
        with open(log_file, "rb") as handle:
            handle.seek(0, 2)
            handle.seek(max(0, handle.tell() - LOG_TAIL_BYTES))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        match = WATCHDOG_LINE_PATTERN.match(line)
        if not match:
            continue
        logged_ts = dt.datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S").timestamp()
        if logged_ts < before_ts:
            return logged_ts
    return None


def preserve_previous_boot(recovery_dir: Path, boot_id: str) -> Dict[str, Any]:
    """Copy the previous boot's last beat and clean marker aside; returns that record ({} if none)."""
    with exclusive_lock(recovery_dir / HEARTBEAT_LOCK_FILE, blocking=True):
        beat = read_json(recovery_dir / HEARTBEAT_FILE)
        # Copied once per boot: after that the heartbeat has cleared the old marker but may not have beaten yet.
        copied = read_json(recovery_dir / PREVIOUS_BOOT_FILE).get("seen_at_boot_id") == boot_id
        if beat.get("boot_id") and beat["boot_id"] != boot_id and not copied:
            marker = read_json(recovery_dir / CLEAN_SHUTDOWN_FILE)
            write_json_atomic(recovery_dir / PREVIOUS_BOOT_FILE, {
                "boot_id": beat["boot_id"], "boot_ts": beat.get("boot_ts"), "last_beat_ts": beat.get("ts"),
                "clean_marker_ts": marker.get("ts") if marker.get("boot_id") == beat["boot_id"] else None,
                "unloaded_jobs": beat.get("unloaded_jobs"), "seen_at_boot_id": boot_id,
            })
        record = read_json(recovery_dir / PREVIOUS_BOOT_FILE)
    return record if record.get("seen_at_boot_id") == boot_id else {}


def peek_previous_boot(recovery_dir: Path, boot_id: str) -> Dict[str, Any]:
    """Read-only twin of `preserve_previous_boot`, for dry runs."""
    beat = read_json(recovery_dir / HEARTBEAT_FILE)
    if beat.get("boot_id") and beat["boot_id"] != boot_id:
        marker = read_json(recovery_dir / CLEAN_SHUTDOWN_FILE)
        return {"boot_ts": beat.get("boot_ts"), "last_beat_ts": beat.get("ts"),
                "unloaded_jobs": beat.get("unloaded_jobs"),
                "clean_marker_ts": marker.get("ts") if marker.get("boot_id") == beat["boot_id"] else None}
    record = read_json(recovery_dir / PREVIOUS_BOOT_FILE)
    return record if record.get("seen_at_boot_id") == boot_id else {}


def read_daemon_crash(recovery_dir: Path, boot_id: str) -> Optional[DaemonCrash]:
    """The newest abnormal daemon exit the heartbeat recorded during this boot."""
    raw = read_json(recovery_dir / DAEMON_CRASH_FILE)
    crashed_ts = number(raw.get("crashed_ts"))
    if raw.get("boot_id") != boot_id or not raw.get("event_id") or crashed_ts is None:
        return None
    return DaemonCrash(str(raw["event_id"]), crashed_ts, number(raw.get("life_started_ts")))


def newest_sign_of_life(settings: Settings, previous: Dict[str, Any], boot_ts: float) -> Tuple[Optional[float], str]:
    """The latest of the last beat, the SIGTERM marker, and the health watchdog's last log line before the boot."""
    beat_ts = number(previous.get("last_beat_ts"))
    watchdog_log = settings.home / "logs" / "health-watchdog" / "watchdog.log"
    watchdog_ts = last_logged_ts_before(watchdog_log, boot_ts)
    if watchdog_ts is None:  # rotated between the crash and now
        watchdog_ts = last_logged_ts_before(Path(str(watchdog_log) + ".1"), boot_ts)
    marker_ts = number(previous.get("clean_marker_ts"))
    candidates = ((beat_ts, "heartbeat"), (marker_ts, "clean shutdown"), (watchdog_ts, "health watchdog log"))
    signs = [(ts, source) for ts, source in candidates
             if ts is not None and ts < boot_ts]
    return max(signs) if signs else (None, "no sign of life on record")


def collect_evidence(settings: Settings, read_only: bool) -> Evidence:
    """Gather everything; `read_only` leaves the recovery folder untouched."""
    boot_id, boot_ts = read_boot_identity()
    if not boot_id or boot_ts is None:
        raise RuntimeError("sysctl did not report the boot session; cannot tell whether the Mac restarted")
    recovery_dir = settings.recovery_dir
    handled = read_json(recovery_dir / LAST_BOOT_FILE)
    previous = (peek_previous_boot if read_only else preserve_previous_boot)(recovery_dir, boot_id)
    last_sign_ts, source = newest_sign_of_life(settings, previous, boot_ts)
    evidence = Evidence(
        boot_id=boot_id, boot_ts=boot_ts, first_run=not handled.get("boot_id"),
        handled_boot_id=str(handled.get("boot_id") or ""), handled_crash_id=str(handled.get("crash_id") or ""),
        last_sign_ts=last_sign_ts, last_sign_source=source,
        previous_boot_ts=number(previous.get("boot_ts")), clean_marker_ts=number(previous.get("clean_marker_ts")),
        daemon_crash=read_daemon_crash(recovery_dir, boot_id),
        unloaded_before=[str(label) for label in previous.get("unloaded_jobs") or []],
    )
    add_shutdown_evidence(evidence, settings.panic_dir)
    return evidence


def add_shutdown_evidence(evidence: Evidence, panic_dir: Path) -> None:
    """wtmp and panic reports for this evidence's boot time (called again after the precondition wait)."""
    wtmp = run_with_deadline([LAST_BIN, "-y", "shutdown", "reboot"], QUICK_COMMAND_DEADLINE_SECONDS)
    records = parse_wtmp(wtmp.stdout)
    evidence.clean_shutdown = previous_shutdown_was_clean(records, evidence.boot_ts)
    judge_heartbeat_stop(evidence, shutdown_before(records, evidence.boot_ts))
    after_ts = evidence.last_sign_ts if evidence.last_sign_ts is not None else evidence.boot_ts
    evidence.panic_files = newest_panic_files(panic_dir, after_ts, evidence.boot_ts)
