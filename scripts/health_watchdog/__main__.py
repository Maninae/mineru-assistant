"""Entry point: one watchdog run (probe, evaluate, act, alert, persist).

Python 3.9 compatible (see config.py).

Run order matters (the missed-run check, file stats plus one launchctl call, runs last): the cheap kernel-level reads (ps, launchctl, sysctl) go first
so they are in hand even if the TCC probe hangs; the OrbStack probe (up to two 30 s
deadlines, more during a restart) runs after the browser checks. The hung-job
killer, the browser stop, orphan termination and the OrbStack restart are the only
actions, all honoured by DRY_RUN (the page-open probe still runs: it opens and closes
one about:blank tab, a read, not a repair); the single message goes out last. Exit code is 0 unless the run itself crashed.
"""

import datetime as dt
import logging
import logging.handlers
import os
import sys
import time
import traceback
from typing import List

from health_watchdog import (
    alerting,
    browser_hygiene,
    evaluate,
    evaluate_browser_open,
    evaluate_missed_runs,
    evaluate_orbstack,
    hung_jobs,
    landline_health,
    missed_runs,
    orbstack_health,
)
from health_watchdog.config import (
    DRY_RUN,
    LOG_DIR,
    LOG_FILE,
    LOG_ROTATE_BYTES,
    LOG_ROTATE_COUNT,
    ORBSTACK_AUTO_RESTART,
    PAUSE_FILE,
    PRIVATE_CONFIG_ERROR,
    STATE_FILE,
    TOP_PROCESS_COUNT,
)
from health_watchdog.findings import Finding
from health_watchdog.plist_inventory import load_launchd_jobs
from health_watchdog.process_table import (
    current_user,
    format_top_cpu,
    format_top_rss,
    index_by_pid,
    outcome_summary,
    read_launchctl_list,
    read_process_table,
)
from health_watchdog.state import decide_alerts, load_state, save_state
from health_watchdog.system_probes import collect_system_snapshot, health_snapshot_line
from health_watchdog.tcc_probe import run_tcc_probe

logger = logging.getLogger("health_watchdog")


def setup_logging() -> None:
    """Rotating file log plus stdout (launchd captures stdout into its own log)."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = logging.handlers.RotatingFileHandler(
        str(LOG_FILE), maxBytes=LOG_ROTATE_BYTES, backupCount=LOG_ROTATE_COUNT)
    file_handler.setFormatter(formatter)
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.setLevel(logging.INFO)
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)


def paused_until_today_or_later() -> bool:
    """Same semantics as cc-job-lib's paused_until_guard: a YYYY-MM-DD >= today pauses."""
    try:
        text = PAUSE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    try:
        until = dt.date.fromisoformat(text)
    except ValueError:
        logger.warning("ignoring malformed pause file %s (%r)", PAUSE_FILE, text)
        return False
    return until >= dt.date.today()


def collect_findings(state: dict, now: dt.datetime) -> List[Finding]:
    """Run every probe and threshold check; take the four permitted actions."""
    findings = []  # type: List[Finding]

    table = read_process_table()
    if not table:
        logger.error("ps returned nothing; process-based checks are skipped this run")
    launchctl_pids = read_launchctl_list()
    jobs = load_launchd_jobs()
    snapshot = collect_system_snapshot(table)
    for probe_error in snapshot.probe_errors:
        logger.warning("probe error: %s", probe_error)
    logger.info("snapshot: %s", health_snapshot_line(snapshot))

    tcc = run_tcc_probe(state.get("tcc_probe_pid"), table)
    state["tcc_probe_pid"] = tcc.probe_pid
    logger.info("tcc probe: %s (%s)", tcc.status, tcc.detail)

    top_cpu = format_top_cpu(table, TOP_PROCESS_COUNT)
    top_rss = format_top_rss(table, TOP_PROCESS_COUNT)
    for finding in (
        evaluate.evaluate_tcc(tcc),
        evaluate.evaluate_tccd_cpu(snapshot, state),
        evaluate.evaluate_memory(snapshot, state, top_rss),
        evaluate.evaluate_load(snapshot, state, top_cpu),
        evaluate.evaluate_disk(snapshot),
        evaluate.evaluate_landline(landline_health.recent_silent_kill_count(now), snapshot),
    ):
        if finding is not None:
            findings.append(finding)

    if table:
        findings.extend(handle_hung_jobs(table, launchctl_pids, jobs, state, now.timestamp()))

    browser = browser_hygiene.inspect_browser(table)
    logger.info("browser: running=%s tabs=%d renderers=%d hottest=%.0f%%",
                browser.server_running, browser.tab_count, len(browser.renderers), browser.hottest_renderer_cpu)
    for tab_finding in (evaluate.evaluate_tab_pile(browser, now.timestamp()),
                        evaluate.evaluate_idle_tabs(browser, now.timestamp())):
        if tab_finding is not None:
            findings.append(tab_finding)
    findings.extend(handle_page_open_probe(browser, table, state, now.timestamp()))
    stop_reason = evaluate.browser_needs_stop(browser, state)
    if stop_reason:
        outcome = browser_hygiene.stop_browser(DRY_RUN)
        stop_summary = "dry run, not stopped" if outcome is None else outcome_summary(outcome)
        logger.warning("browser stop (%s): %s", stop_reason, stop_summary)
        findings.append(evaluate.browser_finding(browser, stop_reason, stop_summary))
    orphans = browser_hygiene.orphaned_profile_processes(table)
    if orphans:
        logger.info("profile Chromium with no browser server process: %s", [row.pid for row in orphans])
    if evaluate.browser_orphans_confirmed(len(orphans), state):
        orphan_pids = [row.pid for row in orphans]
        killed, survivors = ([], []) if DRY_RUN else hung_jobs.terminate_pids(orphan_pids)
        logger.warning("orphaned browser processes %s: dry_run=%s killed=%s survivors=%s",
                       orphan_pids, DRY_RUN, killed, survivors)
        findings.append(evaluate.orphaned_browser_finding(len(orphans), killed, survivors, DRY_RUN))

    findings.extend(handle_orbstack(state, now.timestamp()))
    findings.extend(handle_missed_runs(now))
    return findings


def handle_missed_runs(now: dt.datetime) -> List[Finding]:
    """Scheduled jobs that went quiet for longer than their cadence allows."""
    jobs = missed_runs.collect_job_activity(now)
    stale = evaluate_missed_runs.evaluate_missed_runs(jobs, now.timestamp())
    logger.info("missed runs: %d scheduled job(s) checked, %d past their allowed silence", len(jobs), len(stale))
    return stale


def handle_page_open_probe(browser, table, state: dict, now_ts: float) -> List[Finding]:
    """Open and close an about:blank tab when due; alert on sustained failure."""
    if evaluate_browser_open.probe_is_due(browser, state, now_ts):
        probe = browser_hygiene.probe_page_open()
        evaluate_browser_open.record_probe(state, probe, now_ts)
        logger.info("browser page-open probe: ok=%s (%s)", probe.ok, probe.detail)
    servers = browser_hygiene.browser_server_processes(table)
    server_python = servers[0].command.split()[0] if servers else None
    finding = evaluate_browser_open.evaluate_page_open(state, server_python)
    return [finding] if finding is not None else []


def handle_orbstack(state: dict, now_ts: float) -> List[Finding]:
    """Probe OrbStack, evaluate, and restart it when the evaluator says so."""
    health = orbstack_health.inspect_orbstack()
    if health.liveness != orbstack_health.PROBE_NOT_INSTALLED:
        logger.info("orbstack: %s (%s); %s; stuck-exit pids %s", health.liveness, health.detail,
                    evaluate_orbstack.helper_stats_line(health), health.stuck_exiting_pids)
    verdict = evaluate_orbstack.evaluate_orbstack(health, state, now_ts, ORBSTACK_AUTO_RESTART)
    findings = list(verdict.findings)
    if verdict.restart_reason:
        report = None
        if not DRY_RUN:
            # Cooldown starts (and is persisted) before the attempt, so a crash or
            # timeout mid-restart cannot make the next run restart again.
            evaluate_orbstack.record_restart(state, now_ts)
            save_state(STATE_FILE, state)
            report = orbstack_health.restart_orbstack()
            logger.warning("orbstack restart (%s): came_back=%s after=%s (%s)", verdict.restart_reason,
                           report.came_back, report.liveness_after, report.detail_after)
        findings.append(evaluate_orbstack.restart_finding(verdict.restart_reason, report, DRY_RUN))
    return findings


def handle_hung_jobs(table, launchctl_pids, jobs, state: dict, now_ts: float) -> List[Finding]:
    """Select, kill (skipping already-reported SIGKILL survivors), remember new survivors."""
    findings = []  # type: List[Finding]
    by_pid = index_by_pid(table)
    survivors = hung_jobs.prune_survivor_records(dict(state.get("survivors", {})), by_pid, now_ts)
    known_pids = [int(pid_text) for pid_text in survivors]

    candidates = hung_jobs.select_hung_jobs(table, launchctl_pids, jobs, os.getpid(), current_user())
    if candidates:
        for candidate in candidates:
            logger.warning("hung job: %s root pid %d age %ds pids %s",
                           candidate.name, candidate.root_pid, candidate.age_seconds, candidate.all_pids)
        report = hung_jobs.kill_job_trees(candidates, DRY_RUN, skip_pids=known_pids)
        logger.warning("kill report: dry_run=%s killed=%s survivors=%s known_survivors=%s",
                       report.dry_run, report.killed, report.survivors, report.known_survivors)
        for pid in report.survivors:
            if pid in by_pid:
                survivors[str(pid)] = hung_jobs.process_start_ts(by_pid[pid], now_ts)
        finding = evaluate.hung_jobs_finding(report)
        if finding is not None:
            findings.append(finding)

    state["survivors"] = survivors
    standing = evaluate.survivors_finding(known_pids)
    if standing is not None:
        findings.append(standing)
    return findings


def deliver(message: str) -> None:
    """Every surface that is on; a bounded macOS notification too when none took it or no phone rang."""
    if DRY_RUN:
        logger.info("DRY_RUN: would send:\n%s", message)
        return
    outcome = alerting.send_alert(message)
    if outcome.succeeded:
        logger.info("alert sent (%s)", outcome_summary(outcome))
        if alerting.phone_was_pinged(outcome):
            return
        logger.warning("the alert arrived without ringing the phone: %s", outcome.stderr.strip()[-300:])
    else:
        logger.error("alert send failed: %s %s", outcome_summary(outcome), outcome.stderr.strip()[-300:])
    notify = alerting.notify_macos(message)
    logger.info("macOS notification fallback: %s", outcome_summary(notify))


def run_once() -> int:
    """One full watchdog pass; returns the process exit code."""
    started = time.monotonic()
    now = dt.datetime.now()
    state = load_state(STATE_FILE)
    state["runs"] = int(state.get("runs", 0)) + 1
    logger.info("run %d start%s", state["runs"], " (DRY_RUN)" if DRY_RUN else "")
    if PRIVATE_CONFIG_ERROR:
        logger.warning("ignoring unusable per-install config: %s", PRIVATE_CONFIG_ERROR)

    findings = collect_findings(state, now)
    decision = decide_alerts(findings, state, time.time())
    for finding in findings:
        logger.warning("finding [%s] %s %s | %s", finding.check_id, finding.severity.value,
                       finding.title, " | ".join(finding.details))
    for finding in decision.suppressed:
        logger.info("suppressed by cooldown: %s", finding.check_id)
    for check_id in decision.recovered:
        logger.info("recovered: %s", check_id)

    if decision.to_send or decision.recovered:
        deliver(alerting.format_alert_message(decision.to_send, decision.recovered, now))

    if DRY_RUN:
        logger.info("DRY_RUN: state not persisted")
    else:
        save_state(STATE_FILE, state)
    logger.info("run done in %.1fs: %d finding(s), %d sent, %d suppressed, %d recovered",
                time.monotonic() - started, len(findings), len(decision.to_send),
                len(decision.suppressed), len(decision.recovered))
    return 0


def main() -> int:
    """CLI entry: logging, pause guard, one run, crash -> exit 1 with traceback logged."""
    setup_logging()
    if paused_until_today_or_later():
        logger.info("paused via %s; skipping run", PAUSE_FILE)
        return 0
    try:
        return run_once()
    except Exception:  # noqa: BLE001 - the watchdog must log its own crash, not die silently
        error_text = traceback.format_exc()
        logger.error("watchdog crashed:\n%s", error_text)
        if not DRY_RUN:
            try:
                outcome = alerting.send_alert(alerting.format_crash_message(error_text, dt.datetime.now()))
                logger.info("crash alert: %s", outcome_summary(outcome))
            except Exception:  # noqa: BLE001 - best effort; the log already has the crash
                logger.error("crash alert failed:\n%s", traceback.format_exc())
        return 1


if __name__ == "__main__":
    sys.exit(main())
