"""CLI: `python3 -m security_scan scan | pending | approve` (scripts/ on PYTHONPATH).

Python 3.9 compatible (see config.py).

  scan                         run every collector, write snapshot + raw report; exit 0
                               even with findings, non-zero only if the scan could not run
  pending                      list findings that differ from the baseline (newest snapshot)
  approve --all|--id ID... --note "why"
                               fold pending findings into the baseline (the only writer of
                               approved entries); `--all` skips indicator matches

Exit codes: 0 ok, 1 scan/approve failed to run, 2 usage error or nothing to approve.
The process ends with os._exit so a collector thread stuck in the kernel cannot block exit.
"""

import argparse
import datetime as dt
import json
import logging
import os
import sys
from pathlib import Path
from typing import List, Optional

from security_scan.baseline_store import approve_findings
from security_scan.config import (
    DEFAULT_PROJECT_WALK_MAX_DEPTH,
    MINERU_HOME,
    SNAPSHOT_NAME_PREFIX,
    load_private_config,
    resolve_project_roots,
)
from security_scan.diffing import compute_findings
from security_scan.machine_context import MachineContext
from security_scan.model import FindingKind
from security_scan.scan_pipeline import run_scan
from security_scan.untrusted_text import clean_untrusted, is_safe_finding_id
from security_scan.workspace_files import WorkspacePaths, read_json, write_json_atomically

logger = logging.getLogger("security_scan")


def today_text() -> str:
    """Local date as YYYY-MM-DD (the workspace convention is local time)."""
    return dt.date.today().isoformat()


def newest_snapshot(paths: WorkspacePaths) -> Optional[Path]:
    """Path of the newest dated snapshot, or None."""
    if not paths.snapshot_dir.is_dir():
        return None
    candidates = sorted(path for path in paths.snapshot_dir.glob(SNAPSHOT_NAME_PREFIX + "*.json"))
    return candidates[-1] if candidates else None


def command_scan(paths: WorkspacePaths) -> int:
    """Run the scan and print a one-line summary."""
    private_values, config_error = load_private_config(paths.private_config_file)
    if config_error:
        logger.warning("ignoring per-install config: %s", config_error)
    context = MachineContext(
        home=Path.home(), mineru_home=paths.mineru_home, today=today_text(),
        project_roots=resolve_project_roots(private_values, paths.mineru_home),
    )
    max_depth = int(private_values.get("project_walk_max_depth", DEFAULT_PROJECT_WALK_MAX_DEPTH))
    report = run_scan(paths, context, max_depth)
    summary = report["summary"]
    print("security-scan %s: %d findings (%s), %d collector errors, %.1fs%s -> %s" % (
        report["date"], summary["total_findings"], json.dumps(summary["by_severity_status"], sort_keys=True),
        summary["collector_errors"], report["total_seconds"],
        ", baseline created (%d items)" % report["baseline_item_count"] if report["baseline_created"] else "",
        paths.raw_path(report["date"], "md")))
    return 0


def load_state_for_review(paths: WorkspacePaths):
    """(baseline, snapshot) or raise FileNotFoundError with a readable message."""
    if not paths.baseline_file.exists():
        raise FileNotFoundError("no baseline yet at %s; run `scan` first" % paths.baseline_file)
    snapshot_path = newest_snapshot(paths)
    if snapshot_path is None:
        raise FileNotFoundError("no snapshot under %s; run `scan` first" % paths.snapshot_dir)
    return read_json(paths.baseline_file), read_json(snapshot_path)


def command_pending(paths: WorkspacePaths) -> int:
    """Print every approvable finding (id, kind, severity, summary) from the newest snapshot."""
    baseline, snapshot = load_state_for_review(paths)
    findings = [finding for finding in compute_findings(baseline, snapshot)
                if finding["kind"] != FindingKind.COLLECTOR_ERROR.value]
    print("Pending vs baseline (snapshot %s): %d" % (snapshot.get("date"), len(findings)))
    for finding in findings:
        print("%s  %-8s %-15s %s" % (finding["id"], finding["severity_hint"], finding["kind"],
                                     clean_untrusted(finding["summary"])))
    return 0


def command_approve(paths: WorkspacePaths, approve_all: bool, requested_ids: List[str], note: str) -> int:
    """Approve the selected findings into the baseline; refuse an empty note or empty selection."""
    if not note.strip():
        print("approve needs --note explaining why", file=sys.stderr)
        return 2
    malformed = [requested for requested in requested_ids if not is_safe_finding_id(requested)]
    if malformed:
        print("not a finding id: %s" % ", ".join(clean_untrusted(text, 40) for text in malformed), file=sys.stderr)
        return 2
    baseline, snapshot = load_state_for_review(paths)
    outcome = approve_findings(baseline, snapshot, note.strip(), today_text(), approve_all, requested_ids)
    for unknown in outcome.unknown_ids:
        print("not pending (unknown or already approved): %s" % clean_untrusted(unknown, 40), file=sys.stderr)
    for refused in outcome.refused:
        print("collector errors cannot be approved: %s" % refused, file=sys.stderr)
    if not outcome.approved:
        print("nothing approved")
        return 2
    write_json_atomically(paths.baseline_file, outcome.baseline)
    for finding in outcome.approved:
        print("approved %s  %s" % (finding["id"], clean_untrusted(finding["summary"])))
    return 0


def build_parser() -> argparse.ArgumentParser:
    """argparse definition for the three commands."""
    parser = argparse.ArgumentParser(prog="python3 -m security_scan", description="Daily security scan.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("scan", help="collect, snapshot, diff, write the raw report")
    commands.add_parser("pending", help="list findings not yet approved")
    approve = commands.add_parser("approve", help="fold pending findings into the baseline")
    selection = approve.add_mutually_exclusive_group(required=True)
    selection.add_argument("--all", action="store_true", help="every pending finding except indicator matches")
    selection.add_argument("--id", action="append", dest="ids", default=[], help="a finding id (repeatable)")
    approve.add_argument("--note", required=True, help="why this is approved")
    return parser


def main(argv: List[str]) -> int:
    """Parse arguments and dispatch; workspace = $MINERU_HOME."""
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S", stream=sys.stderr)
    arguments = build_parser().parse_args(argv)
    paths = WorkspacePaths.for_home(Path(os.environ.get("MINERU_HOME", str(MINERU_HOME))))
    try:
        if arguments.command == "scan":
            return command_scan(paths)
        if arguments.command == "pending":
            return command_pending(paths)
        return command_approve(paths, arguments.all, arguments.ids, arguments.note)
    except (OSError, ValueError) as run_error:
        logger.error("%s failed: %s", arguments.command, clean_untrusted(run_error))
        return 1


if __name__ == "__main__":
    exit_code = main(sys.argv[1:])
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code)
