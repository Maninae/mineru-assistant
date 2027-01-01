"""Which missed scheduled jobs run late. Pure decisions; catch_up_runner.py does the running.

Python 3.9 compatible. The default stays "a missed run is not re-fired". A job runs late only
when ALL hold: a reboot was detected, the job is on the install's allowlist, its output is still
useful (`before HH:MM` / `within_hours N`), it has shown no life since the missed slot, it is
loaded, not paused, not running, not due again within 30 minutes, and neither its script nor its
instruction file sends to someone else or deletes.
"""

import datetime as dt
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from health_watchdog.job_schedule import calendar_entries, integer_key
from health_watchdog.missed_runs import file_mtime, newest_file_mtime
from recovery_doctor.settings import (
    CATCH_UP_MAX_DATES, CATCH_UP_NEXT_FIRE_MARGIN_SECONDS, INTERRUPTED_JOB_LOOKBACK_SECONDS,
    REFUSAL_PATTERNS, WINDOW_BEFORE, WINDOW_WITHIN_HOURS, CatchUpRule,
)

RUN = "run"
SKIP = "skip"
REPORT_ONLY = "report only"
MAX_SCAN_DAYS = 40
JOB_LOG_NAME = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.log$")
JOB_LOG_FINISHED_MARKER = "(final rc="
INSTRUCTION_FILE = re.compile(r"\brecurring/[\w.-]+\.md\b")
SCRIPT_READ_LIMIT_BYTES = 400_000


@dataclass
class CatchUpDecision:
    """One missed job: what happens to it and why."""

    label: str
    name: str
    action: str
    reason: str
    missed: List[dt.datetime] = field(default_factory=list)
    run_dates: List[str] = field(default_factory=list)


@dataclass
class MissedJob:
    """Facts about one scheduled job that did not get its run; the input of `decide`."""

    label: str
    name: str
    missed: List[dt.datetime]
    interrupted: bool = False
    running: bool = False
    paused: bool = False
    next_fire: Optional[dt.datetime] = None
    refusal: str = ""


def matches_day(entry: Dict[str, Any], day: dt.date) -> bool:
    """launchd's Month / Day / Weekday keys (0 and 7 are Sunday; Day and Weekday together mean either)."""
    month, day_of_month, weekday = (integer_key(entry, key) for key in ("Month", "Day", "Weekday"))
    if month is not None and month != day.month:
        return False
    day_ok = day_of_month is not None and day_of_month == day.day
    weekday_ok = weekday is not None and weekday % 7 == day.isoweekday() % 7
    return day_ok or weekday_ok or (day_of_month is None and weekday is None)


def fires_between(plist: Dict[str, Any], start: dt.datetime, end: dt.datetime) -> List[dt.datetime]:
    """Every StartCalendarInterval slot in [start, end), oldest first (interval jobs have none)."""
    fires = set()
    first_day = max(start.date(), end.date() - dt.timedelta(days=MAX_SCAN_DAYS))
    for entry in calendar_entries(plist):
        hour, minute = integer_key(entry, "Hour"), integer_key(entry, "Minute")
        day = first_day
        while day <= end.date():
            if matches_day(entry, day):
                for at_hour in (range(24) if hour is None else [hour]):
                    for at_minute in (range(60) if minute is None else [minute]):
                        fire = dt.datetime.combine(day, dt.time(at_hour, at_minute))
                        if start <= fire < end:
                            fires.add(fire)
            day += dt.timedelta(days=1)
    return sorted(fires)


def last_sign_of_life(plist: Dict[str, Any], job_log_dir: Path) -> float:
    """Newest write by the job itself: its log folder and its launchd stdout/stderr files (0.0 if none)."""
    signs = [newest_file_mtime(job_log_dir)]
    signs += [file_mtime(Path(str(plist[key]))) for key in ("StandardOutPath", "StandardErrorPath") if plist.get(key)]
    return max([sign for sign in signs if sign is not None] or [0.0])


def was_cut_off(job_log_dir: Path, started_after: float, stopped_ts: float) -> bool:
    """True when the job's newest run log since `started_after` has no "final rc" line.

    Only jobs that write cc-job-lib style logs can be judged; for the others the answer is False.
    """
    newest_path, newest_ts = None, started_after  # type: Optional[Path], float
    try:
        candidates = [path for path in job_log_dir.iterdir() if JOB_LOG_NAME.match(path.name)]
    except OSError:
        return False
    for path in candidates:
        written = file_mtime(path)
        if written is not None and newest_ts <= written <= stopped_ts + 600:
            newest_path, newest_ts = path, written
    if newest_path is None:
        return False
    try:
        return JOB_LOG_FINISHED_MARKER not in newest_path.read_text(encoding="utf-8", errors="replace")[-4000:]
    except OSError:
        return False


def refusal_reason(plist: Dict[str, Any], workspace: Path) -> str:
    """Why this job may never run late ("" when it may): its argv, scripts, and instruction file are read."""
    arguments = [str(item) for item in plist.get("ProgramArguments", []) if isinstance(item, str)]
    texts = [" ".join(arguments)]
    scripts = [Path(item) for item in arguments if item.startswith("/") and Path(item).suffix in (".sh", ".py")]
    if not scripts:
        return "its script could not be found to check what it does"
    for script in scripts:
        try:
            texts.append(script.read_text(encoding="utf-8", errors="replace")[:SCRIPT_READ_LIMIT_BYTES])
        except OSError:
            return "its script could not be read to check what it does"
    for relative in sorted(set(INSTRUCTION_FILE.findall("\n".join(texts)))):
        try:
            texts.append((workspace / relative).read_text(encoding="utf-8", errors="replace")[:SCRIPT_READ_LIMIT_BYTES])
        except OSError:
            continue  # a comment naming a file that is not there; the job would fail on its own
    everything = "\n".join(texts)
    for pattern, reason in REFUSAL_PATTERNS:
        if re.search(pattern, everything):
            return reason
    return ""


def still_useful(rule: CatchUpRule, newest_missed: dt.datetime, now: dt.datetime) -> Tuple[bool, str]:
    """(useful, reason) for the rule's window at `now`."""
    if rule.window == WINDOW_BEFORE:
        hour, minute = (int(part) for part in rule.window_value.split(":"))
        cutoff = dt.datetime.combine(newest_missed.date(), dt.time(hour, minute))
        return now < cutoff, "late output is only useful before %s" % rule.window_value
    if rule.window == WINDOW_WITHIN_HOURS:
        age_hours = (now - newest_missed).total_seconds() / 3600
        return age_hours <= float(rule.window_value), "only worth running within %g h of its slot" % float(rule.window_value)
    return True, ""


def decide(job: MissedJob, rule: Optional[CatchUpRule], report_only_reason: str, now: dt.datetime) -> CatchUpDecision:
    """The verdict for one missed job (see the module docstring for the rules)."""
    def verdict(action: str, reason: str) -> CatchUpDecision:
        return CatchUpDecision(job.label, job.name, action, reason, job.missed)

    if job.paused:
        return verdict(SKIP, "paused")
    if rule is None:
        return verdict(REPORT_ONLY, report_only_reason or "not on the catch-up list; its next scheduled run covers it")
    if job.refusal:
        return verdict(REPORT_ONLY, "on the catch-up list but refused: %s" % job.refusal)
    if job.running:
        return verdict(SKIP, "already running")
    useful, reason = still_useful(rule, job.missed[-1], now)
    if not useful:
        return verdict(SKIP, reason)
    if job.next_fire is not None and not rule.pass_missed_date:
        if (job.next_fire - now).total_seconds() <= CATCH_UP_NEXT_FIRE_MARGIN_SECONDS:
            return verdict(SKIP, "due again at %s" % job.next_fire.strftime("%H:%M"))
    decision = verdict(RUN, "was cut off mid-run" if job.interrupted else "missed while the Mac was down")
    if rule.pass_missed_date:
        # Dated jobs work on the day before their slot, one run per missed slot, oldest first.
        days = sorted({(fire.date() - dt.timedelta(days=1)).isoformat() for fire in job.missed})
        decision.run_dates = days[-CATCH_UP_MAX_DATES:]
        if len(days) > CATCH_UP_MAX_DATES:
            decision.reason += "; only the newest %d of %d missed dates run" % (CATCH_UP_MAX_DATES, len(days))
    return decision


def cut_off_window_start(stopped: dt.datetime) -> dt.datetime:
    """Earliest slot whose run could still have been going when the Mac stopped."""
    return stopped - dt.timedelta(seconds=INTERRUPTED_JOB_LOOKBACK_SECONDS)
