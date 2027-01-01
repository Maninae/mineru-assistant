"""One recovery, start to finish. The order is the design:

  evidence -> class -> claim the event -> preconditions -> services -> apps -> plan catch-up ->
  scan interrupted work -> brief + Telegram line + inject file -> run the late jobs

Python 3.9 compatible.
- The event is claimed in last-boot.json BEFORE anything is touched, so a doctor that dies
  half-way never repeats an action. The next boot sees `status: running` and widens its
  catch-up window back to the unfinished event.
- The report goes out before the late jobs run (they can take hours), so subagents resume at once.
- A deliberate pause wins: when most scheduled jobs had been unloaded by hand, nothing is started
  and no turn is dispatched, although the reboot loaded those jobs again.
- Nothing is dispatched or caught up offline; the brief on disk is the doctor's own copy.
- A dry run reads the same things and writes nothing at all.
"""

import datetime as dt
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple

from recovery_doctor import delivery, evidence as evidence_module, git_worktrees, interrupted_work
from recovery_doctor import catch_up, preconditions, report as report_module, services
from recovery_doctor.app_state import AppStart
from recovery_doctor.catch_up_runner import (
    CatchUpRunner, PlistMap, collect_missed_jobs, load_scheduled_plists, plan_catch_up, scheduled_labels, unloaded_jobs,
)
from recovery_doctor.classification import (
    DAEMON_CRASH, KERNEL_PANIC, NONE, UNCLEAN_POWER, Evidence, classify, killed_before, life_started_at, stopped_at,
)
from recovery_doctor.files import read_json, write_json_atomic, write_text_atomic
from recovery_doctor.launchd_table import read_launchctl_table
from recovery_doctor.settings import (
    APP_REPORT_WAIT_SECONDS, DAEMON_CRASH_COOLDOWN_MAX_SECONDS, DAEMON_CRASH_COOLDOWN_SECONDS,
    DAEMON_CRASH_QUIET_RESET_SECONDS, Settings,
)

logger = logging.getLogger("recovery_doctor")

STATUS_RUNNING = "running"
STATUS_DONE = "done"


@dataclass
class RunOptions:
    """How this run behaves; faked evidence is only ever allowed together with dry_run."""

    dry_run: bool = False
    now: Optional[dt.datetime] = None
    evidence: Optional[Evidence] = None
    skip_git_check: bool = False


class EventState:
    """last-boot.json: which boot and which daemon crash were handled, and what was kickstarted."""

    def __init__(self, path: Path, dry_run: bool) -> None:
        self.path = path
        self.dry_run = dry_run
        self.values = read_json(path)  # type: Dict[str, Any]

    def save(self) -> None:
        """Persist, except in a dry run."""
        if not self.dry_run:
            write_json_atomic(self.path, self.values)

    def record_baseline(self, evidence: Evidence) -> None:
        """First run ever: this boot counts as handled."""
        self.values = {"boot_id": evidence.boot_id, "boot_ts": evidence.boot_ts, "status": STATUS_DONE,
                       "incident": "baseline",
                       "crash_id": evidence.daemon_crash.event_id if evidence.daemon_crash else ""}
        self.save()

    def crash_cooldown_left(self, now_ts: float) -> float:
        """Seconds until another daemon crash of this boot may be handled."""
        handled = evidence_module.number(self.values.get("crash_handled_ts"))
        if handled is None or handled > now_ts:  # never, or the clock was set back
            return 0.0
        doublings = min(int(evidence_module.number(self.values.get("crash_count")) or 1) - 1, 10)
        cooldown = min(DAEMON_CRASH_COOLDOWN_SECONDS * 2 ** doublings, DAEMON_CRASH_COOLDOWN_MAX_SECONDS)
        return max(0.0, handled + cooldown - now_ts)

    def claim(self, evidence: Evidence, incident: str, now_ts: float, stopped_ts: float) -> float:
        """Mark the event handled; returns where the catch-up window starts."""
        window_start = stopped_ts
        previous_start = evidence_module.number(self.values.get("window_start_ts"))
        if incident != DAEMON_CRASH:
            if self.values.get("status") == STATUS_RUNNING and previous_start is not None:
                window_start = min(window_start, previous_start)
                # The reboot in between loaded the paused jobs again; the pause is still the operator's wish.
                evidence.unloaded_before = sorted(
                    set(evidence.unloaded_before) | set(self.values.get("unloaded_before") or []))
                evidence.heartbeat_stopped = evidence.heartbeat_stopped or self.values.get("heartbeat_stopped") is True
            self.values = {"boot_id": evidence.boot_id, "boot_ts": evidence.boot_ts, "kickstarted": {},
                           "window_start_ts": window_start, "crash_id": "",
                           "unloaded_before": evidence.unloaded_before, "heartbeat_stopped": evidence.heartbeat_stopped}
            self.values["status"] = STATUS_RUNNING
        else:
            last_handled = evidence_module.number(self.values.get("crash_handled_ts"))
            quiet = last_handled is None or now_ts - last_handled > DAEMON_CRASH_QUIET_RESET_SECONDS
            self.values["crash_count"] = 1 if quiet else int(self.values.get("crash_count") or 0) + 1
            self.values["crash_handled_ts"] = now_ts
        if evidence.daemon_crash is not None:
            self.values["crash_id"] = evidence.daemon_crash.event_id
        self.values.update({"incident": incident, "handled_ts": now_ts})
        self.save()
        return window_start

    def claim_kickstart(self, label: str) -> bool:
        """True once per service per boot; recorded before the caller acts."""
        kickstarted = self.values.setdefault("kickstarted", {})
        if label in kickstarted:
            return False
        kickstarted[label] = time.time()
        self.save()
        return True

    def finish(self) -> None:
        """The late jobs are over."""
        self.values["status"] = STATUS_DONE
        self.save()


def check_services(settings: Settings, state: EventState, dry_run: bool, report: report_module.RecoveryReport) -> None:
    """Services first, then whether every served port has something behind it."""
    report.services = services.ServiceRecovery(state.claim_kickstart, dry_run).recover(settings.services)
    if not settings.tailscale_bin:
        return
    targets = preconditions.read_serve_targets(settings.tailscale_bin)
    if targets is None:
        report.notes.append("The Tailscale serve configuration could not be read")
    else:
        report.silent_ports = services.unanswered_serve_ports(targets)


def scan_interrupted(
    settings: Settings, evidence: Evidence, incident: str, options: RunOptions, report: report_module.RecoveryReport,
) -> None:
    """Subagents, shell tasks, dirty worktrees, and (after a hard stop) repository health."""
    worktrees = git_worktrees.discover_worktrees(settings.worktree_roots)
    window = (killed_before(evidence, incident), stopped_at(evidence, incident), life_started_at(evidence, incident))
    report.work.agents = interrupted_work.scan_agents(settings, window[0], window[1], window[2], worktrees)
    report.work.shell_tasks = interrupted_work.scan_shell_tasks(settings, window[0], window[1], window[2])
    report.dirty = git_worktrees.dirty_worktrees(worktrees)
    if incident in (UNCLEAN_POWER, KERNEL_PANIC) and not options.skip_git_check:
        report.damaged = git_worktrees.damaged_repositories(worktrees)


def paused_by_hand(settings: Settings, evidence: Evidence, incident: str) -> Tuple[Set[str], bool]:
    """(jobs someone had unloaded, whether that means "keep quiet").

    After a reboot launchd has loaded every job again, so the answer comes from the last heartbeat.
    """
    plists = load_scheduled_plists(settings)
    scheduled = set(scheduled_labels(plists))
    if incident == DAEMON_CRASH:
        table = read_launchctl_table()
        unloaded = set(unloaded_jobs(plists, table)) if table is not None else set()
    else:
        unloaded = set(evidence.unloaded_before) & scheduled
        if evidence.heartbeat_stopped:
            return scheduled, True
    return unloaded, len(unloaded) * 2 > len(scheduled)


def plan_late_jobs(
    settings: Settings, incident: str, window_start: dt.datetime, now: dt.datetime, report: report_module.RecoveryReport,
    unloaded: Set[str],
) -> PlistMap:
    """Decide the catch-up; a daemon crash misses no scheduled job, so it plans none."""
    if incident == DAEMON_CRASH:
        return {}
    table = read_launchctl_table()
    if table is None:
        report.notes.append("launchctl did not answer, so missed jobs were not checked")
        return {}
    plists = load_scheduled_plists(settings)
    if report.held:
        unloaded = set(plists)  # also the few jobs that were left loaded
    report.catch_up = plan_catch_up(
        settings, collect_missed_jobs(settings, plists, table, window_start, now, unloaded), now)
    return plists


def hold_late_jobs_offline(report: report_module.RecoveryReport) -> None:
    """Every late job needs the network; without it each one would only fail and send an alert."""
    for decision in report.catch_up:
        if decision.action == catch_up.RUN:
            decision.action, decision.reason = catch_up.SKIP, "no network"


def publish(
    settings: Settings, report: report_module.RecoveryReport, options: RunOptions, online: bool,
) -> Optional[Path]:
    """Brief, Telegram line, inject file. The inject file goes last: it may start a turn at once."""
    brief_path = settings.report_dir / ("recovery-%s.md" % report.recovered.strftime("%Y-%m-%d-%H%M"))
    brief, line = report_module.render_brief(report), report_module.telegram_line(report)
    message = report_module.session_message(report, str(brief_path), settings.owner_name)
    if options.dry_run:
        print("\n--- would send on Telegram ---\n%s\n\n--- would write %s ---\n%s\n--- would dispatch to the main session ---\n%s"
              % (line, brief_path, brief, message))
        return None
    write_text_atomic(brief_path, brief)
    if not delivery.send_telegram_line(settings, line):
        logger.error("the Telegram line was not confirmed")
    delivery.write_inject_file(settings, message, dt.datetime.now(), dispatch_now=online and not report.held)
    return brief_path


def run_late_jobs(
    settings: Settings, plists: PlistMap, report: report_module.RecoveryReport, brief_path: Path, time_used: float,
) -> None:
    """Run what was approved, add the results to the brief, and queue a quiet note if something failed."""
    results = CatchUpRunner(settings, plists).run_all(report.catch_up, time_used)
    if not results:
        return
    text = report_module.render_catch_up_results(results, dt.datetime.now())
    write_text_atomic(brief_path, brief_path.read_text(encoding="utf-8").rstrip() + "\n\n" + text)
    failed = [result for result in results if not result.ok]
    if failed:
        delivery.write_inject_file(settings, "Some late jobs did not finish after the recovery:\n%s\nReport: %s" % (
            report_module.render_catch_up_results(failed), brief_path), dt.datetime.now(), dispatch_now=False)


def skip_while_paused(settings: Settings) -> None:
    """Count this boot as handled, so lifting the pause later does not recover a stale event."""
    evidence = evidence_module.collect_evidence(settings, read_only=False)
    EventState(settings.recovery_dir / evidence_module.LAST_BOOT_FILE, dry_run=False).record_baseline(evidence)


def recover(settings: Settings, options: RunOptions) -> str:
    """One run of the doctor; returns the class it acted on."""
    now = options.now or dt.datetime.now()
    evidence = options.evidence or evidence_module.collect_evidence(settings, read_only=options.dry_run)
    state = EventState(settings.recovery_dir / evidence_module.LAST_BOOT_FILE, options.dry_run)
    incident = classify(evidence)
    logger.info("class: %s (boot %s, last sign %s from %s, clean=%s, panics=%d)", incident,
                dt.datetime.fromtimestamp(evidence.boot_ts), evidence.last_sign_ts, evidence.last_sign_source,
                evidence.clean_shutdown, len(evidence.panic_files))
    if evidence.first_run:
        logger.info("first run: this boot is the baseline, nothing to recover")
        state.record_baseline(evidence)
        return NONE
    if incident == NONE:
        return NONE
    cooldown = state.crash_cooldown_left(now.timestamp()) if incident == DAEMON_CRASH else 0.0
    if cooldown > 0:
        logger.warning("daemon crashed again within the cooldown (%d s left); not handled", cooldown)
        return NONE

    stopped_ts = stopped_at(evidence, incident)
    window_start = dt.datetime.fromtimestamp(state.claim(evidence, incident, now.timestamp(), stopped_ts))
    report = report_module.RecoveryReport(
        incident=incident, stopped=dt.datetime.fromtimestamp(stopped_ts), recovered=now,
        stopped_source=evidence.last_sign_source, not_restarted=list(settings.not_restarted_notes))
    report.notes += ["Config problem: %s" % error for error in settings.config_errors]
    if incident != DAEMON_CRASH:  # the machine never went away
        ready = preconditions.wait_for_preconditions(settings, options.dry_run)
        report.missing_preconditions = ready.missing
        report.notes += ready.notes
    if incident != DAEMON_CRASH and options.evidence is None:
        # A panic report can be written minutes after login; look again now that we have waited.
        heartbeat_stopped = evidence.heartbeat_stopped  # may come from an unfinished recovery
        evidence_module.add_shutdown_evidence(evidence, settings.panic_dir)
        evidence.heartbeat_stopped = evidence.heartbeat_stopped or heartbeat_stopped
        report.incident = incident = classify(evidence)
    report.panic_files = evidence.panic_files
    unloaded, report.held = paused_by_hand(settings, evidence, incident)
    if unloaded and incident != DAEMON_CRASH:
        report.notes.append("%d scheduled jobs had been unloaded by hand; the restart loaded them again" % len(unloaded))

    check_services(settings, state, options.dry_run, report)
    app_starts = [AppStart(spec, options.dry_run, now.timestamp(), held=report.held) for spec in settings.apps]
    plan_time = options.now or dt.datetime.now()
    plists = plan_late_jobs(settings, incident, window_start, plan_time, report, unloaded)
    scan_interrupted(settings, evidence, incident, options, report)
    wait_until = time.monotonic() + APP_REPORT_WAIT_SECONDS
    report.apps = [start.result(max(0.0, wait_until - time.monotonic())) for start in app_starts]
    online, waited = preconditions.wait_for_model_network(settings, options.dry_run)
    if online:
        report.missing_preconditions = [name for name in report.missing_preconditions if name != "network"]
    else:
        report.notes.append("No network after the wait: nothing was dispatched or caught up")
        hold_late_jobs_offline(report)
    brief_path = publish(settings, report, options, online)
    if brief_path is not None:
        run_late_jobs(settings, plists, report, brief_path, waited)
    state.finish()
    return incident
