"""Security scan R12: approve appends the log first (with the sha256 of the exact bytes it is about to
write) and then replaces the baseline atomically, so a run that dies in between is recoverable by
re-running approve, and the integrity check stays quiet afterwards."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import __main__ as cli  # noqa: E402
from security_scan import scan_pipeline  # noqa: E402
from security_scan.model import CollectorResult, make_item  # noqa: E402
from security_scan.workspace_files import WorkspacePaths  # noqa: E402

STATE = {"value": "1"}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """Fake collectors, fixed date, init done, then a change scanned."""
    monkeypatch.setattr(scan_pipeline, "build_context", lambda context, max_depth: {"fake": 0.0})
    monkeypatch.setattr(scan_pipeline.collectors, "registered_collectors", lambda: [
        ("agent_configuration", lambda context: CollectorResult(items=[make_item("skill|a", "s", {"v": STATE["value"]})]), 5)])
    monkeypatch.setattr(scan_pipeline.known_bad_indicators, "make_collector",
                        lambda path, fallback=None: (lambda context: CollectorResult()))
    monkeypatch.setattr(scan_pipeline, "prune_dated_files", lambda directory, prefix, keep: [])
    monkeypatch.setattr(cli, "today_text", lambda: "2026-01-02")
    monkeypatch.setenv("MINERU_HOME", str(tmp_path / "ws"))
    STATE["value"] = "1"
    assert cli.main(["init"]) == 0
    STATE["value"] = "2"
    assert cli.main(["scan"]) == 0
    return WorkspacePaths.for_home(tmp_path / "ws")


def critical_subjects(paths):
    """Critical finding subjects of today's report."""
    report = json.loads(paths.raw_path("2026-01-02", "json").read_text())
    return [finding["subject"] for finding in report["findings"] if finding["severity_hint"] == "critical"]


def test_crash_between_log_and_baseline_is_recoverable(workspace, monkeypatch):
    real_replace = cli.write_bytes_atomically

    def crash_on_baseline(path, data):
        if path == workspace.baseline_file:
            raise OSError("simulated crash")
        return real_replace(path, data)

    monkeypatch.setattr(cli, "write_bytes_atomically", crash_on_baseline)
    log_before = workspace.approvals_log.read_text()
    assert cli.main(["approve", "--all", "--note", "first try"]) == 1
    assert len(workspace.approvals_log.read_text()) > len(log_before)
    monkeypatch.setattr(cli, "write_bytes_atomically", real_replace)
    assert cli.main(["approve", "--all", "--note", "second try"]) == 0
    STATE["value"] = "2"
    assert cli.main(["scan"]) == 0
    assert critical_subjects(workspace) == []


def test_the_logged_hash_is_the_hash_of_the_written_bytes(workspace):
    assert cli.main(["approve", "--all", "--note", "ok"]) == 0
    last = json.loads(workspace.approvals_log.read_text().splitlines()[-1])
    assert last["baseline_sha256"] == hashlib.sha256(workspace.baseline_file.read_bytes()).hexdigest()
