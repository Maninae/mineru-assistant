"""Security scan R8: approve/pending read only TODAY's snapshot from a completed scan; a snapshot or raw
report dated in the future is a critical finding and never treated as current."""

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
    """Fake collectors, fixed date, init done."""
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
    return WorkspacePaths.for_home(tmp_path / "ws")


def plant_future_snapshot(paths):
    """A forged snapshot dated after today that would 'approve' a different state."""
    forged = json.loads(paths.snapshot_path("2026-01-02").read_text())
    forged["collectors"]["agent_configuration"]["items"][0]["facts"] = {"v": "forged"}
    paths.snapshot_path("2099-12-31").write_text(json.dumps(forged))


def test_pending_and_approve_ignore_a_future_snapshot(workspace, capsys):
    STATE["value"] = "2"
    assert cli.main(["scan"]) == 0
    plant_future_snapshot(workspace)
    capsys.readouterr()
    assert cli.main(["pending"]) == 0
    assert "(snapshot 2026-01-02)" in capsys.readouterr().out
    assert cli.main(["approve", "--all", "--note", "ok"]) == 0
    baseline = json.loads(workspace.baseline_file.read_text())
    assert baseline["collectors"]["agent_configuration"]["skill|a"]["facts"] == {"v": "2"}


def test_approve_refuses_without_a_completed_scan_today(workspace):
    workspace.raw_path("2026-01-02", "json").unlink() if workspace.raw_path("2026-01-02", "json").exists() else None
    assert cli.main(["approve", "--all", "--note", "ok"]) != 0


def test_future_dated_files_are_critical_in_the_scan(workspace):
    plant_future_snapshot(workspace)
    (workspace.raw_dir).mkdir(parents=True, exist_ok=True)
    workspace.raw_path("2099-01-01", "json").write_text("{}")
    cli.main(["scan"])
    report = json.loads(workspace.raw_path("2026-01-02", "json").read_text())
    critical = [finding["subject"] for finding in report["findings"] if finding["severity_hint"] == "critical"]
    assert any(subject.startswith("future_dated_scan_file") for subject in critical)
