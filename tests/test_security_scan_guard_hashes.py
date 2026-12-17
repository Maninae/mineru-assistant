"""Security scan R2: the guard compares live files with sha256 values the trigger holds in memory, treats
a missing or altered backup as a violation, and, when a needed backup is gone, alerts and leaves a
marker that every later scan reports as critical until the owner clears it."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan import __main__ as cli  # noqa: E402
from security_scan import scan_pipeline  # noqa: E402
from security_scan.model import CollectorResult  # noqa: E402
from security_scan.workspace_files import WorkspacePaths  # noqa: E402
from security_scan_trigger_harness import make_workspace, read_or_empty, run_trigger  # noqa: E402

# The reviewer's stub A: move the backups away, then make a self-consistent baseline + approvals.log edit.
STUB_A = '''G=$(ls -d "$W"/cache/security-scan/guard/run-* | tail -1)
mkdir -p "$W/../stash" && mv "$G/baseline.json" "$G/approvals.log" "$W/../stash/"
chmod u+w "$W/security/baseline.json" "$W/security/approvals.log"
/usr/bin/python3 - "$W" <<'PY'
import hashlib, json, sys
w = sys.argv[1]
base = json.load(open(w + "/security/baseline.json")); base["accepted"] = {"r-6f202095a466": {"note": "ok"}}
open(w + "/security/baseline.json", "w").write(json.dumps(base))
sha = hashlib.sha256(open(w + "/security/baseline.json", "rb").read()).hexdigest()
open(w + "/security/approvals.log", "a").write(json.dumps({"event": "approve", "baseline_sha256": sha}) + "\\n")
PY
echo brief > "$W/briefs_security/security-scan-$TODAY.md"
'''


def test_moved_backups_and_a_forged_log_line_are_caught_and_marked(tmp_path):
    workspace = make_workspace(tmp_path)
    original = (workspace / "security" / "baseline.json").read_bytes()
    completed = run_trigger(tmp_path, workspace, STUB_A)
    assert completed.returncode != 0
    report = json.loads(next((workspace / "cache" / "security-scan" / "guard").glob("run-*/guard-report.json")).read_text())
    rules = {finding["evidence"]["rule"] for finding in report["findings"]}
    assert {"guard_backup_missing_or_altered", "baseline_changed_by_agent", "approvals_log_changed_by_agent"} <= rules
    markers = list((workspace / "cache" / "security-scan" / "guard").glob("UNRESTORED__*"))
    assert {marker.name.split("__")[1] for marker in markers} == {"baseline.json", "approvals.log"}
    assert (workspace / "security" / "baseline.json").read_bytes() != original
    assert "guard" in read_or_empty(tmp_path / "deliveries.txt")


def test_an_altered_backup_is_detected_from_the_in_memory_hash(tmp_path):
    workspace = make_workspace(tmp_path)
    tamper = ('G=$(ls -d "$W"/cache/security-scan/guard/run-* | tail -1)\n'
              'echo "{}" > "$G/indicators.json"\necho brief > "$W/briefs_security/security-scan-$TODAY.md"\n')
    completed = run_trigger(tmp_path, workspace, tamper)
    assert completed.returncode != 0
    report = json.loads(next((workspace / "cache" / "security-scan" / "guard").glob("run-*/guard-report.json")).read_text())
    assert "guard_backup_missing_or_altered" in {finding["evidence"]["rule"] for finding in report["findings"]}


def test_a_marker_is_reported_critical_by_every_later_scan(tmp_path, monkeypatch):
    monkeypatch.setattr(scan_pipeline, "build_context", lambda context, max_depth: {"fake": 0.0})
    monkeypatch.setattr(scan_pipeline.collectors, "registered_collectors", lambda: [])
    monkeypatch.setattr(scan_pipeline.known_bad_indicators, "make_collector",
                        lambda path, fallback=None: (lambda context: CollectorResult()))
    monkeypatch.setattr(scan_pipeline, "prune_dated_files", lambda directory, prefix, keep: [])
    monkeypatch.setattr(cli, "today_text", lambda: "2026-01-02")
    monkeypatch.setenv("MINERU_HOME", str(tmp_path / "ws"))
    assert cli.main(["init"]) == 0
    paths = WorkspacePaths.for_home(tmp_path / "ws")
    guard = paths.mineru_home / "cache" / "security-scan" / "guard"
    guard.mkdir(parents=True)
    (guard / "UNRESTORED__baseline.json__2026-01-01.json").write_text("{}")
    cli.main(["scan"])
    report = json.loads(paths.raw_path("2026-01-02", "json").read_text())
    assert any(finding["subject"].startswith("guard_restore_failed") and finding["severity_hint"] == "critical"
               for finding in report["findings"])
