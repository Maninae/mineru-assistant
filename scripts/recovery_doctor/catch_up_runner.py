"""Collects missed jobs from launchd's plists and runs the approved ones, one at a time.

Python 3.9 compatible.

- A plain job is started with `launchctl kickstart`, so it runs under its own plist (environment,
  log files, permissions) exactly as if its slot had fired.
- A dated job (`pass_missed_date`) needs the missed date as an argument, which launchd cannot
  pass; it runs as a child with the plist's argv, environment, and folder plus the date.
- Sequential, in config order, inside one total budget; the window, pauses, and the job's own
  schedule are checked again right before each start, because earlier jobs can take hours.
"""

import datetime as dt
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Tuple

from health_watchdog.missed_runs import label_suffix, load_plists, load_registry, pause_status
from health_watchdog.subprocess_deadline import CommandOutcome, run_with_deadline
from recovery_doctor import catch_up
from recovery_doctor.launchd_table import LaunchdRow, kickstart, read_launchctl_table
from recovery_doctor.settings import (
    CATCH_UP_DEFAULT_JOB_SECONDS, CATCH_UP_JOB_GRACE_SECONDS, CATCH_UP_POLL_SECONDS,
    CATCH_UP_NEXT_FIRE_MARGIN_SECONDS, CATCH_UP_TOTAL_BUDGET_SECONDS, CatchUpRule, Settings,
)

logger = logging.getLogger("recovery_doctor")

PlistMap = Dict[str, Tuple[Path, Dict[str, Any]]]


@dataclass
class CatchUpResult:
    """How one late run ended."""

    name: str
    ok: bool
    detail: str


def load_scheduled_plists(settings: Settings) -> PlistMap:
    """label -> (path, plist) for every watched prefix, LaunchAgents first."""
    return load_plists((settings.launch_agents_dir,) + settings.extra_plist_dirs, settings.scheduled_label_prefixes)


def unloaded_jobs(plists: PlistMap, table: Dict[str, LaunchdRow]) -> List[str]:
    """Scheduled jobs whose plist is installed but which launchd does not have: paused by hand."""
    return sorted(label for label in scheduled_labels(plists) if label not in table)


def scheduled_labels(plists: PlistMap) -> List[str]:
    """Labels that run on a calendar or an interval (services excluded)."""
    return [label for label, (_, plist) in plists.items()
            if not plist.get("KeepAlive") and (plist.get("StartCalendarInterval") or plist.get("StartInterval"))]


def collect_missed_jobs(
    settings: Settings, plists: PlistMap, table: Dict[str, LaunchdRow], stopped: dt.datetime, now: dt.datetime,
    paused_by_hand: AbstractSet[str] = frozenset(),
) -> List[catch_up.MissedJob]:
    """Loaded calendar jobs with a slot inside the dark window, or cut off right before it.

    `paused_by_hand`: jobs that were unloaded before the outage (a reboot loads them again).
    """
    registry = load_registry(settings.home / "config" / "launchd-jobs.json", settings.launchd_prefix)
    allowed = {rule.label for rule in settings.catch_up}
    jobs = []  # type: List[catch_up.MissedJob]
    for label in sorted(plists):
        plist = plists[label][1]
        if label not in table or plist.get("KeepAlive"):
            continue
        suffix = label_suffix(label, settings.scheduled_label_prefixes)
        job_log_dir = settings.home / "logs" / suffix
        last_life_ts = catch_up.last_sign_of_life(plist, job_log_dir)
        missed = [fire for fire in catch_up.fires_between(plist, stopped, now) if fire.timestamp() > last_life_ts]
        interrupted = False
        if not missed:
            recent = catch_up.fires_between(plist, catch_up.cut_off_window_start(stopped), stopped)
            if not recent:
                continue
            interrupted = (last_life_ts <= stopped.timestamp() + 600
                           and catch_up.was_cut_off(job_log_dir, recent[-1].timestamp(), stopped.timestamp()))
            if not interrupted:
                continue
            missed = recent[-1:]
        upcoming = catch_up.fires_between(plist, now, now + dt.timedelta(days=1))
        jobs.append(catch_up.MissedJob(
            label=label, name=str(registry.get(label, {}).get("display_name")
                     or (suffix if label.startswith(settings.launchd_prefix + ".") else label)), missed=missed,
            interrupted=interrupted, running=table[label].pid is not None,
            paused=label in paused_by_hand or pause_status(suffix, settings.home / "cache" / "paused-jobs", now.date())[0],
            next_fire=upcoming[0] if upcoming else None,
            refusal=catch_up.refusal_reason(plist, settings.home) if label in allowed else "",
        ))
    return jobs


def plan_catch_up(settings: Settings, jobs: List[catch_up.MissedJob], now: dt.datetime) -> List[catch_up.CatchUpDecision]:
    """Decisions in allowlist order, then everything else."""
    rules = {rule.label: rule for rule in settings.catch_up}
    order = {rule.label: position for position, rule in enumerate(settings.catch_up)}
    ordered = sorted(jobs, key=lambda job: (order.get(job.label, len(order)), job.label))
    return [catch_up.decide(job, rules.get(job.label), settings.report_only_reasons.get(job.label, ""), now)
            for job in ordered]


class CatchUpRunner:
    """Runs the `RUN` decisions; commands, clock, and sleep are injectable for tests."""

    def __init__(
        self, settings: Settings, plists: PlistMap,
        start: Callable[[str], CommandOutcome] = kickstart,
        read_table: Callable[[], Optional[Dict[str, LaunchdRow]]] = read_launchctl_table,
        run: Callable[..., CommandOutcome] = run_with_deadline,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        now: Callable[[], dt.datetime] = dt.datetime.now,
    ) -> None:
        self.settings = settings
        self.plists = plists
        self.start = start
        self.read_table = read_table
        self.run = run
        self.sleep = sleep
        self.monotonic = monotonic
        self.now = now

    def run_all(self, decisions: List[catch_up.CatchUpDecision], time_used: float = 0.0) -> List[CatchUpResult]:
        """One result per late run attempted (or dropped); `time_used` is taken off the budget."""
        rules = {rule.label: rule for rule in self.settings.catch_up}
        deadline = self.monotonic() + CATCH_UP_TOTAL_BUDGET_SECONDS - time_used
        results = []  # type: List[CatchUpResult]
        for decision in decisions:
            if decision.action == catch_up.RUN:
                results.extend(self.run_one(decision, rules[decision.label], deadline))
        return results

    def reason_to_skip(self, label: str, rule: CatchUpRule) -> str:
        """What changed since the plan: a pause, or the job's own slot coming up ("" when nothing)."""
        now = self.now()
        suffix = label_suffix(label, self.settings.scheduled_label_prefixes)
        if pause_status(suffix, self.settings.home / "cache" / "paused-jobs", now.date())[0]:
            return "paused meanwhile"
        table = self.read_table()
        if table is not None and label not in table:
            return "unloaded meanwhile"
        margin = dt.timedelta(seconds=CATCH_UP_NEXT_FIRE_MARGIN_SECONDS)
        if not rule.pass_missed_date and catch_up.fires_between(self.plists[label][1], now, now + margin):
            return "due again soon"
        return ""

    def run_one(self, decision: catch_up.CatchUpDecision, rule: CatchUpRule, deadline: float) -> List[CatchUpResult]:
        """Re-check the window and the budget, then run (once, or once per missed date)."""
        useful, reason = catch_up.still_useful(rule, decision.missed[-1], self.now())
        changed = self.reason_to_skip(decision.label, rule)
        if changed or not useful:
            reason = changed or reason
            return [CatchUpResult(decision.name, False, "not run: %s" % reason)]
        results = []  # type: List[CatchUpResult]
        for run_date in decision.run_dates or [""]:
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                results.append(CatchUpResult(decision.name, False, "not run: the catch-up time budget ran out"))
                break
            logger.info("catch-up: %s %s", decision.label, run_date)
            runner = self.run_dated if run_date else self.run_plain
            ok, detail = runner(decision.label, run_date, remaining)
            results.append(CatchUpResult((decision.name + " " + run_date).strip(), ok, detail))
        return results

    def job_seconds(self, label: str, remaining: float) -> float:
        """The plist's own TimeOut (plus grace), capped by what is left of the budget."""
        timeout = self.plists[label][1].get("TimeOut")
        seconds = timeout if isinstance(timeout, int) and timeout > 0 else CATCH_UP_DEFAULT_JOB_SECONDS
        return min(seconds + CATCH_UP_JOB_GRACE_SECONDS, remaining)

    def run_dated(self, label: str, run_date: str, remaining: float) -> Tuple[bool, str]:
        """Child process with the plist's argv and environment plus the missed date."""
        plist = self.plists[label][1]
        environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        environment.update({str(k): str(v) for k, v in dict(plist.get("EnvironmentVariables", {})).items()})
        outcome = self.run([str(item) for item in plist["ProgramArguments"]] + [run_date],
                           self.job_seconds(label, remaining), env=environment,
                           cwd=str(plist.get("WorkingDirectory") or self.settings.home))
        if outcome.status != "ok":
            return False, "did not finish (%s)" % outcome.status
        return outcome.returncode == 0, "exit %s" % outcome.returncode

    def run_plain(self, label: str, _run_date: str, remaining: float) -> Tuple[bool, str]:
        """Kickstart, then wait for the label to go idle; a job still running at the limit is left alone."""
        if not self.start(label).succeeded:
            return False, "launchctl could not start it"
        limit = self.monotonic() + self.job_seconds(label, remaining)
        while self.monotonic() < limit:
            self.sleep(CATCH_UP_POLL_SECONDS)
            row = (self.read_table() or {}).get(label)
            if row is not None and row.pid is None:
                return row.last_exit_status == 0, "exit %d" % row.last_exit_status
        return False, "still running when the wait ended"
