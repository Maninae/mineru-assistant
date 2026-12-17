"""The `scan` command: collect, snapshot, compare, report.

Python 3.9 compatible (see config.py).

Order:
  1. load the approved baseline; if missing or unusable, write a report with one critical
     finding and stop (a scan NEVER creates or seeds the baseline; only `init` does)
  2. shared context: process table, socket table, project walk (each under a deadline)
  3. every registered collector, then the indicator collector, one at a time,
     each in a deadline-bounded thread (a hang or crash is a collector error)
  4. write today's snapshot
  5. integrity findings + findings vs baseline, first-seen dates, raw report (.json + .md); retention
`run_init` (the `init` command) seeds the FAQ and watch list, collects, and creates the baseline.
The machine is only read; the only writes are under the workspace paths.
"""

import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from security_scan import collectors
from security_scan.baseline_integrity import (
    append_approvals_log,
    integrity_finding,
    integrity_findings,
    read_approvals_log,
    structure_problem,
    unusable_baseline_finding,
)
from security_scan.agent_write_guard import UNRESTORED_MARKER_PREFIX
from security_scan.baseline_store import create_baseline
from security_scan.collector_runner import SKIPPED_FOR_BUDGET, ScanBudget, run_collector, run_with_thread_deadline
from security_scan.collectors import known_bad_indicators
from security_scan.config import (
    PROJECT_TREE_DEADLINE_SECONDS,
    QUICK_COMMAND_DEADLINE_SECONDS,
    RAW_NAME_PREFIX,
    RETAINED_RAW_REPORT_COUNT,
    RETAINED_SNAPSHOT_COUNT,
    SCAN_REPORT_RESERVE_SECONDS,
    SCAN_TOTAL_BUDGET_SECONDS,
    SCHEMA_VERSION,
    SNAPSHOT_NAME_PREFIX,
)
from security_scan.home_paths import tildify_value
from security_scan.diffing import annotate_first_seen, compute_findings
from security_scan.machine_context import MachineContext
from security_scan.model import SETUP_SECTION_NAME, CollectorResult
from security_scan.report_payload import build_report
from security_scan.process_inventory import read_process_inventory
from security_scan.project_tree import walk_project_roots
from security_scan.report_markdown import render_markdown
from security_scan.untrusted_text import clean_untrusted
from security_scan.socket_table import NETSTAT_TCP_ARGV, NETSTAT_UDP_ARGV, parse_netstat_output
from security_scan.bounded_io import describe_failure, run_command
from security_scan.workspace_files import (
    WorkspacePaths,
    prune_dated_files,
    read_json,
    json_bytes,
    seed_from_templates,
    write_bytes_atomically,
    write_json_atomically,
    write_text_atomically,
)

logger = logging.getLogger("security_scan")
# Exit code of a scan that had no usable baseline (the report says why).
EXIT_NO_BASELINE = 3


def read_socket_table() -> list:
    """TCP + UDP rows from netstat; raises RuntimeError if TCP cannot be read."""
    rows = []
    for argv in (NETSTAT_TCP_ARGV, NETSTAT_UDP_ARGV):
        outcome = run_command(argv)
        if not outcome.succeeded:
            raise RuntimeError(describe_failure(outcome))
        rows.extend(parse_netstat_output(outcome.stdout))
    return rows


def build_context(context: MachineContext, max_depth: int) -> Dict[str, float]:
    """Fill processes / sockets / project_tree, each under its own deadline; return timings."""
    timings = {}  # type: Dict[str, float]
    steps = (
        ("processes", read_process_inventory, QUICK_COMMAND_DEADLINE_SECONDS * 3),
        ("sockets", read_socket_table, QUICK_COMMAND_DEADLINE_SECONDS * 3),
        ("project_tree", lambda: walk_project_roots(context.project_roots, max_depth), PROJECT_TREE_DEADLINE_SECONDS),
    )
    for name, work, deadline in steps:
        allowance = context.budget.allowance(deadline) if context.budget is not None else deadline
        if allowance <= 0:
            context.setup_errors[name] = SKIPPED_FOR_BUDGET
            continue
        value, error, seconds = run_with_thread_deadline(work, allowance)
        timings[name] = round(seconds, 2)
        if error:
            context.setup_errors[name] = error
            logger.warning("context %s failed: %s", name, clean_untrusted(error))
        else:
            setattr(context, name, value)
    return timings


def section_of(result: CollectorResult, home: Path) -> Dict[str, Any]:
    """A CollectorResult as its snapshot section, home shown as `~` in every field."""
    return tildify_value({
        "items": result.items, "complete": result.complete, "failed_sources": sorted(set(result.failed_sources)),
        "errors": result.errors, "violations": result.violations, "indicator_matches": result.indicator_matches,
        "notes": result.notes, "seconds": result.seconds, "report_removed": result.report_removed,
    }, home)


def run_all_collectors(context: MachineContext, paths: WorkspacePaths) -> None:
    """Every collector in order, then the indicator collector; results land in context.results."""
    plan = collectors.registered_collectors()
    plan.append((collectors.INDICATORS_COLLECTOR_NAME, known_bad_indicators.make_collector(paths.indicators_file),
                 collectors.deadline_for(collectors.INDICATORS_COLLECTOR_NAME)))
    for name, collect, deadline in plan:
        context.results[name] = run_collector(name, lambda collect=collect: collect(context), deadline, context.budget)


def build_snapshot(context: MachineContext, setup_timings: Dict[str, float]) -> Dict[str, Any]:
    """Today's snapshot; setup failures are attached as errors of a `scan_setup` section."""
    sections = {name: section_of(result, context.home) for name, result in context.results.items()}
    sections[SETUP_SECTION_NAME] = {
        "items": [], "complete": False, "failed_sources": [], "violations": [], "indicator_matches": [],
        "errors": ["%s: %s" % (name, error) for name, error in sorted(context.setup_errors.items())],
        "notes": ["project walk visited %d directories under %d roots" % (
            context.project_tree.directories_visited, len(context.project_tree.roots))] if context.project_tree else [],
        "seconds": round(sum(setup_timings.values()), 2),
    }
    if context.project_tree is not None:
        sections[SETUP_SECTION_NAME]["errors"].extend(context.project_tree.errors[:20])
        sections[SETUP_SECTION_NAME]["notes"].extend(context.project_tree.notes[:20])
    sections[SETUP_SECTION_NAME] = tildify_value(sections[SETUP_SECTION_NAME], context.home)
    return {"schema": SCHEMA_VERSION, "date": context.today, "collectors": sections, "setup_seconds": setup_timings}


def collect_snapshot(paths: WorkspacePaths, context: MachineContext, max_depth: int) -> Dict[str, Any]:
    """Run the shared context and every collector under one time budget, write today's snapshot, return it."""
    context.budget = ScanBudget(SCAN_TOTAL_BUDGET_SECONDS, SCAN_REPORT_RESERVE_SECONDS)
    setup_timings = build_context(context, max_depth)
    run_all_collectors(context, paths)
    snapshot = build_snapshot(context, setup_timings)
    write_json_atomically(paths.snapshot_path(context.today), snapshot)
    return snapshot


def run_init(paths: WorkspacePaths, context: MachineContext, max_depth: int, note: str) -> Dict[str, Any]:
    """`init`: seed FAQ + watch list if absent, collect, and write a NEW baseline (the only creator).

    The caller has already refused to overwrite an existing baseline without --force-reinit.
    """
    seeded_files = seed_from_templates(paths)
    snapshot = collect_snapshot(paths, context, max_depth)
    baseline = create_baseline(snapshot, context.today)
    baseline_bytes = json_bytes(baseline)
    append_approvals_log(paths.approvals_log, "init", context.today, [], note, baseline_bytes, baseline)
    write_bytes_atomically(paths.baseline_file, baseline_bytes)
    return {"items": sum(len(section) for section in baseline["collectors"].values()),
            "sections": len(baseline["collectors"]), "seeded_files": seeded_files}


def load_usable_baseline(paths: WorkspacePaths) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """(baseline, state, problem): state is "compared", "missing", or "invalid"."""
    if not paths.baseline_file.exists():
        return None, "missing", ""
    try:
        baseline = read_json(paths.baseline_file)
    except (OSError, ValueError) as load_error:
        return None, "invalid", "cannot parse: %s" % type(load_error).__name__
    problem = structure_problem(baseline)
    return (None, "invalid", problem) if problem else (baseline, "compared", "")


def earlier_snapshot_count(paths: WorkspacePaths) -> int:
    """How many dated snapshots exist (evidence that a baseline once did)."""
    return len(list(paths.snapshot_dir.glob(SNAPSHOT_NAME_PREFIX + "*.json"))) if paths.snapshot_dir.is_dir() else 0


def future_dated_findings(paths: WorkspacePaths, today: str) -> List[Dict[str, Any]]:
    """A critical finding per snapshot or raw report dated after today (planted to look current)."""
    findings = []  # type: List[Dict[str, Any]]
    for directory, prefix in ((paths.snapshot_dir, SNAPSHOT_NAME_PREFIX), (paths.raw_dir, RAW_NAME_PREFIX)):
        for path in sorted(directory.glob(prefix + "*")) if directory.is_dir() else []:
            date_text = path.name[len(prefix):len(prefix) + 10]
            if date_text > today:
                findings.append(integrity_finding(
                    "future_dated_scan_file|%s" % path.name,
                    "A scan file is dated in the future (%s); it is never read as current" % date_text,
                    {"file": path.name}))
    return findings


def unrestored_marker_findings(paths: WorkspacePaths) -> List[Dict[str, Any]]:
    """A critical finding per UNRESTORED guard marker (a trust file the guard could not restore)."""
    guard_root = paths.mineru_home / "cache" / "security-scan" / "guard"
    return [integrity_finding("guard_restore_failed|%s" % marker.name,
                              "The agent-write guard could not restore %s on %s; restore it from a trusted copy and delete the marker"
                              % (marker.name.split("__")[1], marker.name.split("__")[-1][:10]), {"marker": marker.name})
            for marker in (sorted(guard_root.glob(UNRESTORED_MARKER_PREFIX + "*")) if guard_root.is_dir() else [])]


def write_raw_report(paths: WorkspacePaths, report: Dict[str, Any]) -> None:
    """Raw JSON (source of truth) and its Markdown view."""
    write_json_atomically(paths.raw_path(report["date"], "json"), report)
    write_text_atomically(paths.raw_path(report["date"], "md"), render_markdown(report))


def run_scan(paths: WorkspacePaths, context: MachineContext, max_depth: int) -> Tuple[Dict[str, Any], int]:
    """The `scan` command: (raw report payload, exit code). Never writes the baseline.

    No usable baseline: nothing is collected; the report holds one critical finding and the
    exit code is EXIT_NO_BASELINE.
    """
    started = time.monotonic()
    baseline, state, problem = load_usable_baseline(paths)
    if baseline is None:
        finding = unusable_baseline_finding(state == "missing", earlier_snapshot_count(paths), problem)
        annotate_first_seen([finding], {}, context.today)
        report = build_report(context.today, [finding], time.monotonic() - started, baseline_state=state)
        write_raw_report(paths, report)
        return report, EXIT_NO_BASELINE
    snapshot = collect_snapshot(paths, context, max_depth)
    findings = (integrity_findings(baseline, paths.baseline_file, paths.approvals_log)
                + future_dated_findings(paths, context.today) + unrestored_marker_findings(paths)
                + compute_findings(baseline, snapshot))
    try:
        first_seen = read_json(paths.first_seen_file) if paths.first_seen_file.exists() else {}
    except (OSError, ValueError):
        first_seen = {}
    write_json_atomically(paths.first_seen_file, annotate_first_seen(findings, first_seen, context.today))
    log_entries = read_approvals_log(paths.approvals_log) if paths.approvals_log.exists() else []
    report = build_report(context.today, findings, time.monotonic() - started, snapshot, baseline, log_entries=log_entries)
    write_raw_report(paths, report)
    for directory, prefix, keep in ((paths.snapshot_dir, SNAPSHOT_NAME_PREFIX, RETAINED_SNAPSHOT_COUNT),
                                    (paths.raw_dir, RAW_NAME_PREFIX, RETAINED_RAW_REPORT_COUNT)):
        for problem_line in prune_dated_files(directory, prefix, keep):
            logger.warning("%s", clean_untrusted(problem_line))
    return report, 0
