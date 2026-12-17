"""The `scan` command: collect, snapshot, compare, report.

Python 3.9 compatible (see config.py).

Order:
  1. seed `security/` FAQ + indicators from the engine templates if absent
  2. shared context: process table, socket table, project walk (each under a deadline)
  3. every registered collector, then the indicator collector, one at a time,
     each in a deadline-bounded thread (a hang or crash is a collector error)
  4. write today's snapshot; create the baseline on the first run, or seed
     sections for collectors the baseline has never seen
  5. findings vs baseline, first-seen dates, raw report (.json + .md); retention
The machine is only read; the only writes are under the workspace paths.
"""

import logging
import time
from pathlib import Path
from typing import Any, Dict, List

from security_scan import collectors
from security_scan.baseline_store import create_baseline, seed_missing_collectors
from security_scan.collector_runner import run_collector, run_with_thread_deadline
from security_scan.collectors import known_bad_indicators
from security_scan.config import (
    PROJECT_TREE_DEADLINE_SECONDS,
    QUICK_COMMAND_DEADLINE_SECONDS,
    RAW_NAME_PREFIX,
    RETAINED_RAW_REPORT_COUNT,
    RETAINED_SNAPSHOT_COUNT,
    SCHEMA_VERSION,
    SNAPSHOT_NAME_PREFIX,
)
from security_scan.home_paths import tildify_value
from security_scan.diffing import annotate_first_seen, compute_findings
from security_scan.machine_context import MachineContext
from security_scan.model import SETUP_SECTION_NAME, CollectorResult, FindingKind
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
    seed_from_templates,
    write_json_atomically,
    write_text_atomically,
)

logger = logging.getLogger("security_scan")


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
        value, error, seconds = run_with_thread_deadline(work, deadline)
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
        context.results[name] = run_collector(name, lambda collect=collect: collect(context), deadline)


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
    sections[SETUP_SECTION_NAME] = tildify_value(sections[SETUP_SECTION_NAME], context.home)
    return {"schema": SCHEMA_VERSION, "date": context.today, "collectors": sections, "setup_seconds": setup_timings}


def load_or_create_baseline(paths: WorkspacePaths, snapshot: Dict[str, Any], today: str) -> Dict[str, Any]:
    """(baseline, created_now, seeded collector names) handling for this run."""
    if not paths.baseline_file.exists():
        baseline = create_baseline(snapshot, today)
        write_json_atomically(paths.baseline_file, baseline)
        return {"baseline": baseline, "created": True, "seeded": sorted(baseline["collectors"])}
    baseline = read_json(paths.baseline_file)
    seeded = seed_missing_collectors(baseline, snapshot)
    if seeded:
        write_json_atomically(paths.baseline_file, baseline)
    return {"baseline": baseline, "created": False, "seeded": seeded}


def inventory_rows(snapshot: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Per collector: item count, unchanged-vs-baseline count, seconds, completeness, notes."""
    rows = {}  # type: Dict[str, Dict[str, Any]]
    for name, section in snapshot["collectors"].items():
        approved = baseline.get("collectors", {}).get(name)
        unchanged = None
        if approved is not None:
            unchanged = sum(1 for item in section["items"]
                            if item["id"] in approved and approved[item["id"]].get("facts") == item.get("facts"))
        rows[name] = {"items": len(section["items"]), "unchanged": unchanged, "seconds": section["seconds"],
                      "complete": section["complete"], "notes": section["notes"]}
    return rows


def build_report(snapshot: Dict[str, Any], baseline_state: Dict[str, Any], findings: List[Dict[str, Any]],
                 total_seconds: float, seeded_files: List[str]) -> Dict[str, Any]:
    """The raw report payload (also rendered to Markdown)."""
    baseline = baseline_state["baseline"]
    errors = [finding for finding in findings if finding["kind"] == FindingKind.COLLECTOR_ERROR.value]
    others = [finding for finding in findings if finding["kind"] != FindingKind.COLLECTOR_ERROR.value]
    counts = {}  # type: Dict[str, Dict[str, int]]
    for finding in others:
        row = counts.setdefault(finding["severity_hint"], {})
        row[finding["status"]] = row.get(finding["status"], 0) + 1
    return {
        "date": snapshot["date"], "schema": SCHEMA_VERSION,
        "baseline_state": "created" if baseline_state["created"] else "compared",
        "baseline_created": baseline_state["created"], "baseline_seeded_collectors": baseline_state["seeded"],
        "baseline_created_on": baseline.get("created"), "approval_count": len(baseline.get("approvals", [])),
        "baseline_item_count": sum(len(section) for section in baseline.get("collectors", {}).values()),
        "summary": {"by_severity_status": counts, "total_findings": len(others), "collector_errors": len(errors)},
        "findings": others, "collector_errors": errors,
        "inventory": inventory_rows(snapshot, baseline), "total_seconds": round(total_seconds, 1),
        "seeded_workspace_files": seeded_files,
    }


def run_scan(paths: WorkspacePaths, context: MachineContext, max_depth: int) -> Dict[str, Any]:
    """The whole scan; returns the raw report payload. Raises only if the workspace cannot be written."""
    started = time.monotonic()
    seeded_files = seed_from_templates(paths)
    setup_timings = build_context(context, max_depth)
    run_all_collectors(context, paths)
    snapshot = build_snapshot(context, setup_timings)
    write_json_atomically(paths.snapshot_path(context.today), snapshot)
    baseline_state = load_or_create_baseline(paths, snapshot, context.today)
    findings = compute_findings(baseline_state["baseline"], snapshot, diff_items=not baseline_state["created"])
    try:
        first_seen = read_json(paths.first_seen_file) if paths.first_seen_file.exists() else {}
    except (OSError, ValueError):
        first_seen = {}
    write_json_atomically(paths.first_seen_file, annotate_first_seen(findings, first_seen, context.today))
    report = build_report(snapshot, baseline_state, findings, time.monotonic() - started, seeded_files)
    write_json_atomically(paths.raw_path(context.today, "json"), report)
    write_text_atomically(paths.raw_path(context.today, "md"), render_markdown(report))
    for directory, prefix, keep in ((paths.snapshot_dir, SNAPSHOT_NAME_PREFIX, RETAINED_SNAPSHOT_COUNT),
                                    (paths.raw_dir, RAW_NAME_PREFIX, RETAINED_RAW_REPORT_COUNT)):
        for problem in prune_dated_files(directory, prefix, keep):
            logger.warning("%s", clean_untrusted(problem))
    return report
