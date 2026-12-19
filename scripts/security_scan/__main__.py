"""CLI: `python3 -m security_scan scan | pending | approve` (scripts/ on PYTHONPATH).

Python 3.9 compatible (see config.py).

  init [--force-reinit --note]  create the approved baseline and seed the FAQ + watch list
                               (the ONLY creator; refuses to overwrite without --force-reinit)
  scan                         run every collector, write snapshot + raw report; exit 0 even
                               with findings; 3 when the baseline is missing/unusable (never created here)
  pending                      list findings that differ from the baseline (newest snapshot)
  inspect <finding-id>         read-only investigation of one finding in today's report (no shell)
  verify-agent-writes --backup <dir>
                               after the agent step: restore any trust file it broke; non-zero if so
  check-indicators [--only-new-since YYYY-MM-DD]
                               evaluate watch-list entries against the machine now
  intent-evidence              trigger only: gather commit, owner-message, and install records for today's
                               findings into cache/security-scan/evidence/ (read-only on the machine)
  approve --all|--id ID... --note "why"
                               fold pending findings into the baseline (the only writer of
                               approved entries); `--all` skips indicator matches

Exit codes: 0 ok, 1 failed to run, 2 usage error or nothing to approve, 3 no usable baseline.
The process ends with os._exit so a collector thread stuck in the kernel cannot block exit.
"""

import argparse
import datetime as dt
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import List

from security_scan.baseline_store import approve_findings
from security_scan.config import (
    DEFAULT_PROJECT_WALK_MAX_DEPTH,
    MINERU_HOME,
    load_private_config,
    resolve_project_roots,
)
from security_scan.diffing import compute_findings
from security_scan.machine_context import MachineContext
from security_scan.model import FindingKind
from security_scan.agent_permissions import agent_cli_arguments, agent_settings, environment_problems
from security_scan.agent_write_guard import verify_agent_writes
from security_scan.telegram_message import sanitized_message, telegram_text_path
from security_scan.attention_summary import attention_message, is_weekly_status_day
from security_scan.research_step import (
    captured_research_text,
    filled_research_prompt,
    research_cli_arguments,
    research_output_path,
    research_settings,
)
from security_scan.baseline_integrity import append_approvals_log
from security_scan.collector_runner import run_with_thread_deadline
from security_scan.intent_evidence_report import (
    STEP_DEADLINE_SECONDS,
    build_payload,
    summary_line,
    unavailable_payload,
    write_evidence,
)
from security_scan.investigation import FindingNotFound, inspect_finding, load_finding
from security_scan.live_indicator_check import check_indicators_now, is_iso_date
from security_scan.scan_pipeline import build_context, run_init, run_scan
from security_scan.untrusted_text import clean_untrusted, is_safe_finding_id, is_safe_note
from security_scan.workspace_files import (
    WorkspacePaths,
    json_bytes,
    prune_dated_files,
    read_json,
    write_bytes_atomically,
    write_text_atomically,
    write_json_atomically,
)

logger = logging.getLogger("security_scan")
GUARD_RUN_PREFIX = "run-"
# Hard wall-clock limits for the agent-facing commands (a stuck step is abandoned; os._exit ends the process).
INSPECT_DEADLINE_SECONDS = 60
CHECK_INDICATORS_DEADLINE_SECONDS = 180
MAX_RAW_TELEGRAM_BYTES = 64 * 1024
RETAINED_GUARD_RUN_COUNT = 30


def today_text() -> str:
    """Local date as YYYY-MM-DD (the workspace convention is local time)."""
    return dt.date.today().isoformat()


def machine_context_for(paths: WorkspacePaths):
    """(MachineContext, max walk depth) from the per-install config."""
    private_values, config_error = load_private_config(paths.private_config_file)
    if config_error:
        logger.warning("ignoring per-install config: %s", clean_untrusted(config_error))
    context = MachineContext(
        home=Path.home(), mineru_home=paths.mineru_home, today=today_text(),
        project_roots=resolve_project_roots(private_values, paths.mineru_home),
    )
    return context, int(private_values.get("project_walk_max_depth", DEFAULT_PROJECT_WALK_MAX_DEPTH))


def command_scan(paths: WorkspacePaths) -> int:
    """Run the scan and print a one-line summary; non-zero when there was no usable baseline."""
    context, max_depth = machine_context_for(paths)
    report, exit_code = run_scan(paths, context, max_depth)
    summary = report["summary"]
    print("security-scan %s: %d findings (%s), %d collector errors, %.1fs, baseline %s -> %s" % (
        report["date"], summary["total_findings"], json.dumps(summary["by_severity_status"], sort_keys=True),
        summary["collector_errors"], report["total_seconds"], report["baseline_state"],
        paths.raw_path(report["date"], "md")))
    return exit_code


def command_init(paths: WorkspacePaths, force_reinit: bool, note: str) -> int:
    """Create the baseline (the only creator); refuse to overwrite unless --force-reinit with a note."""
    if paths.baseline_file.exists() and not force_reinit:
        print("a baseline already exists at %s; use --force-reinit --note \"why\" to replace it" % paths.baseline_file,
              file=sys.stderr)
        return 2
    if force_reinit and not is_safe_note(note):
        print("--force-reinit needs --note using only letters, digits, spaces, '.', ',', '-'", file=sys.stderr)
        return 2
    context, max_depth = machine_context_for(paths)
    summary = run_init(paths, context, max_depth, note.strip() or "initial baseline")
    print("security-scan init %s: baseline created with %d items in %d sections%s" % (
        context.today, summary["items"], summary["sections"],
        "; seeded " + ", ".join(summary["seeded_files"]) if summary["seeded_files"] else ""))
    return 0


def load_state_for_review(paths: WorkspacePaths):
    """(baseline, TODAY's snapshot) or FileNotFoundError.

    Only the snapshot named for today counts, and only when today's raw report shows a
    completed comparison: a file that merely sorts last (a planted or future-dated one)
    is never read as the current state.
    """
    if not paths.baseline_file.exists():
        raise FileNotFoundError("no baseline yet at %s; run `init` first" % paths.baseline_file)
    today = today_text()
    snapshot_path, report_path = paths.snapshot_path(today), paths.raw_path(today, "json")
    if not snapshot_path.exists() or not report_path.exists():
        raise FileNotFoundError("no completed scan today (%s); run `scan` first" % today)
    report = read_json(report_path)
    if report.get("date") != today or report.get("baseline_state") != "compared":
        raise FileNotFoundError("today's scan did not complete a comparison; run `scan` first")
    snapshot = read_json(snapshot_path)
    if snapshot.get("date") != today:
        raise FileNotFoundError("today's snapshot file is not dated today")
    return read_json(paths.baseline_file), snapshot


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
    if not is_safe_note(note):
        print("approve needs --note of 1-300 characters using only letters, digits, spaces, '.', ',', '-'",
              file=sys.stderr)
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
    approved_ids = [finding["id"] for finding in outcome.approved]
    baseline_bytes = json_bytes(outcome.baseline)
    append_approvals_log(paths.approvals_log, "approve", today_text(), approved_ids, note.strip(),
                         baseline_bytes, outcome.baseline)
    write_bytes_atomically(paths.baseline_file, baseline_bytes)
    for finding in outcome.approved:
        print("approved %s  %s" % (finding["id"], clean_untrusted(finding["summary"])))
    return 0


def command_inspect(paths: WorkspacePaths, finding_identifier: str) -> int:
    """Read-only investigation of one finding from today's report (id validated; no shell anywhere)."""
    if not is_safe_finding_id(finding_identifier):
        print("not a finding id: %s" % clean_untrusted(finding_identifier, 40), file=sys.stderr)
        return 2
    try:
        load_finding(paths, today_text(), finding_identifier)
    except FindingNotFound as missing:
        print("finding %s: %s" % (finding_identifier, missing), file=sys.stderr)
        return 2
    lines, error, _seconds = run_with_thread_deadline(
        lambda: inspect_finding(paths, today_text(), finding_identifier, Path.home()), INSPECT_DEADLINE_SECONDS)
    if error:
        print("inspect %s stopped: %s" % (finding_identifier, clean_untrusted(error)), file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


def command_check_indicators(paths: WorkspacePaths, since: str) -> int:
    """Evaluate watch-list entries (optionally only those added since a date) against the machine now."""
    if since and not is_iso_date(since):
        print("--only-new-since needs YYYY-MM-DD", file=sys.stderr)
        return 2
    context, max_depth = machine_context_for(paths)
    lines, error, _seconds = run_with_thread_deadline(
        lambda: check_indicators_now(paths, context, max_depth, since, build_context), CHECK_INDICATORS_DEADLINE_SECONDS)
    if error:
        print("check-indicators stopped: %s" % clean_untrusted(error), file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


def command_verify_agent_writes(paths: WorkspacePaths, backup: str, expectations: List[str]) -> int:
    """Check the agent's writes against the in-memory hashes and the backup; restore violations; non-zero if any."""
    backup_path = Path(backup)
    guard_root = paths.mineru_home / "cache" / "security-scan" / "guard"
    if not backup_path.is_dir() or guard_root.resolve() not in backup_path.resolve().parents:
        print("--backup must be a run folder under %s" % guard_root, file=sys.stderr)
        return 2
    expected = dict(item.split("=", 1) for item in expectations if "=" in item)
    findings = verify_agent_writes(paths, backup_path, expected, today_text())
    for finding in findings:
        print("GUARD %s: %s" % (finding["id"], clean_untrusted(finding["summary"])))
    prune_dated_files(guard_root, GUARD_RUN_PREFIX, RETAINED_GUARD_RUN_COUNT)
    print("verify-agent-writes: %d violations%s" % (len(findings), ", files restored" if findings else ""))
    return 1 if findings else 0


def command_agent_setup(paths: WorkspacePaths, settings_out: str, args_out: str) -> int:
    """Write today's agent --settings JSON and CLI-args file; non-zero (and nothing written) if unsafe to start."""
    problems = environment_problems(paths.mineru_home)
    if problems:
        for problem in problems:
            print("agent not started: %s" % clean_untrusted(problem), file=sys.stderr)
        return 1
    settings_path = Path(settings_out)
    write_json_atomically(settings_path, agent_settings(paths.mineru_home, today_text(), Path.home()))
    Path(args_out).write_text("\n".join(agent_cli_arguments(settings_path)) + "\n", encoding="utf-8")
    return 0


def command_telegram_message(paths: WorkspacePaths, out: str) -> int:
    """Write the sanitized, capped Telegram message from the agent's text; 1 when there is none."""
    source = telegram_text_path(paths.mineru_home, today_text())
    if not source.is_file() or source.is_symlink():
        return 1
    message = sanitized_message(source.read_text(encoding="utf-8", errors="replace")[:MAX_RAW_TELEGRAM_BYTES])
    if message is None:
        return 1
    Path(out).write_text(message + "\n", encoding="utf-8")
    return 0


def command_research_setup(paths: WorkspacePaths, settings_out: str, args_out: str, prompt_out: str) -> int:
    """Write the research call's --settings JSON, CLI-argument file, and filled prompt."""
    settings_path = Path(settings_out)
    write_json_atomically(settings_path, research_settings(paths.mineru_home, Path.home()))
    Path(args_out).write_text("\n".join(research_cli_arguments(settings_path)) + "\n", encoding="utf-8")
    Path(prompt_out).write_text(filled_research_prompt(today_text()), encoding="utf-8")
    return 0


def command_research_capture(paths: WorkspacePaths, raw: str, exit_code: int) -> int:
    """Sanitize the research call's captured stdout into cache/security-scan/research/<today>.md."""
    raw_path = Path(raw)
    raw_text = ""
    if raw_path.is_file() and not raw_path.is_symlink():
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
    output = research_output_path(paths.mineru_home, today_text())
    output.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomically(output, captured_research_text(raw_text, today_text(), exit_code))
    return 0


NOTHING_TO_SEND_EXIT = 3
# The evidence step's own work stops at STEP_DEADLINE_SECONDS; this outer limit abandons a stuck read.
INTENT_EVIDENCE_OUTER_DEADLINE_SECONDS = STEP_DEADLINE_SECONDS + 15


def error_class_of(error: str) -> str:
    """The exception class name from run_with_thread_deadline's error text ("Timeout" when abandoned)."""
    head = error.split(":", 1)[0].strip()
    return head if head.isidentifier() else "Timeout"


def command_intent_evidence(paths: WorkspacePaths) -> int:
    """Write today's intent evidence (exit 1 when only an `unavailable` record could be written)."""
    today = today_text()
    payload, error, _seconds = run_with_thread_deadline(
        lambda: build_payload(paths, today, Path.home(), time.time()), INTENT_EVIDENCE_OUTER_DEADLINE_SECONDS)
    if error:
        payload = unavailable_payload(today, error_class_of(error))
    for retention_error in write_evidence(paths, payload):
        logger.warning("%s", clean_untrusted(retention_error))
    print(summary_line(payload))
    return 1 if payload["status"] == "unavailable" else 0


def todays_raw_report(paths: WorkspacePaths, today: str):
    """Today's raw report, or None when there is no readable one dated today."""
    report_path = paths.raw_path(today, "json")
    if not report_path.is_file() or report_path.is_symlink():
        return None
    try:
        report = read_json(report_path)
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) and report.get("date") == today else None


def command_attention_line(paths: WorkspacePaths, out: str) -> int:
    """Write the trigger's own message for today (exit 0), or exit 3 when nothing needs saying."""
    today = today_text()
    message = attention_message(todays_raw_report(paths, today), today, is_weekly_status_day(today))
    if message is None:
        return NOTHING_TO_SEND_EXIT
    Path(out).write_text(message + "\n", encoding="utf-8")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """argparse definition for the three commands."""
    parser = argparse.ArgumentParser(prog="python3 -m security_scan", description="Daily security scan.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("scan", help="collect, snapshot, diff, write the raw report (never writes the baseline)")
    init = commands.add_parser("init", help="create the approved baseline (the only command that does)")
    init.add_argument("--force-reinit", action="store_true", help="replace an existing baseline")
    init.add_argument("--note", default="", help="why (required with --force-reinit)")
    commands.add_parser("pending", help="list findings not yet approved")
    approve = commands.add_parser("approve", help="fold pending findings into the baseline")
    selection = approve.add_mutually_exclusive_group(required=True)
    selection.add_argument("--all", action="store_true", help="every pending finding except indicator matches")
    selection.add_argument("--id", action="append", dest="ids", default=[], help="a finding id (repeatable)")
    approve.add_argument("--note", required=True, help="why this is approved")
    inspect = commands.add_parser("inspect", help="read-only investigation of one finding in today's report")
    inspect.add_argument("finding_id", help="a finding id from today's raw report")
    guard = commands.add_parser("verify-agent-writes", help="enforce the trust rules after the agent step")
    guard.add_argument("--backup", required=True, help="the run's backup folder under cache/security-scan/guard/")
    guard.add_argument("--expect", action="append", default=[], help="<file>=<sha256|absent> taken before the agent ran")
    setup = commands.add_parser("agent-setup", help="trigger only: write the review agent's settings and CLI args")
    setup.add_argument("--settings-out", required=True)
    setup.add_argument("--args-out", required=True)
    telegram = commands.add_parser("telegram-message", help="trigger only: sanitize the agent's Telegram text")
    telegram.add_argument("--out", required=True)
    research = commands.add_parser("research-setup", help="trigger only: settings, arguments, and prompt for the research call")
    research.add_argument("--settings-out", required=True)
    research.add_argument("--args-out", required=True)
    research.add_argument("--prompt-out", required=True)
    capture = commands.add_parser("research-capture", help="trigger only: sanitize the research call's output")
    capture.add_argument("--raw", required=True)
    capture.add_argument("--exit-code", type=int, required=True)
    attention = commands.add_parser("attention-line",
                                    help="trigger only: the mechanical verdict on today's report (exit 3 = nothing to send)")
    attention.add_argument("--out", required=True)
    commands.add_parser("intent-evidence", help="trigger only: records that might explain today's findings")
    check = commands.add_parser("check-indicators", help="evaluate the watch list against the machine now")
    check.add_argument("--only-new-since", default="", help="only entries added on or after YYYY-MM-DD")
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
        if arguments.command == "init":
            return command_init(paths, arguments.force_reinit, arguments.note)
        if arguments.command == "inspect":
            return command_inspect(paths, arguments.finding_id)
        if arguments.command == "verify-agent-writes":
            return command_verify_agent_writes(paths, arguments.backup, arguments.expect)
        if arguments.command == "agent-setup":
            return command_agent_setup(paths, arguments.settings_out, arguments.args_out)
        if arguments.command == "telegram-message":
            return command_telegram_message(paths, arguments.out)
        if arguments.command == "research-setup":
            return command_research_setup(paths, arguments.settings_out, arguments.args_out, arguments.prompt_out)
        if arguments.command == "research-capture":
            return command_research_capture(paths, arguments.raw, arguments.exit_code)
        if arguments.command == "attention-line":
            return command_attention_line(paths, arguments.out)
        if arguments.command == "intent-evidence":
            return command_intent_evidence(paths)
        if arguments.command == "check-indicators":
            return command_check_indicators(paths, arguments.only_new_since)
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
