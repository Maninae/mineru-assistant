"""Security scan S5: a deleted or broken watch list is critical, never silently re-seeded,
and known-bad checks still run from the engine's seed list held in memory."""

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import scan_pipeline  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.model import CollectorResult, make_item  # noqa: E402
from security_scan.report_markdown import render_markdown  # noqa: E402
from security_scan.workspace_files import WorkspacePaths  # noqa: E402


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """Fake collectors; the REAL indicator collector runs."""
    monkeypatch.setattr(scan_pipeline, "build_context", lambda context, max_depth: {"fake": 0.0})
    monkeypatch.setattr(scan_pipeline.collectors, "registered_collectors", lambda: [
        ("platform_posture", lambda context: CollectorResult(items=[make_item("posture|sip", "sip", {"value": "on"})]), 5)])
    monkeypatch.setattr(scan_pipeline, "prune_dated_files", lambda directory, prefix, keep: [])
    return WorkspacePaths.for_home(tmp_path / "ws")


def run(paths, command):
    """init or scan on a fixed date with no real probes."""
    context = MachineContext(home=paths.mineru_home, mineru_home=paths.mineru_home, project_roots=[], today="2026-01-02")
    if command == "init":
        return scan_pipeline.run_init(paths, context, 1, "initial")
    return scan_pipeline.run_scan(paths, context, 1)[0]


@pytest.mark.parametrize("damage", ["delete", "malformed"])
def test_unusable_watch_list_is_critical_and_not_rewritten(workspace, damage):
    run(workspace, "init")
    if damage == "delete":
        workspace.indicators_file.unlink()
    else:
        workspace.indicators_file.write_text("{broken")
    report = run(workspace, "scan")
    critical = [finding for finding in report["findings"] if finding["severity_hint"] == "critical"]
    assert [finding["evidence"]["rule"] for finding in critical] == ["watch_list_unusable"]
    assert "watch_list_unusable" in render_markdown(report) or "watch list" in render_markdown(report)
    assert (not workspace.indicators_file.exists()) if damage == "delete" else workspace.indicators_file.read_text() == "{broken"
    notes = report["inventory"]["known_bad_indicators"]["notes"]
    assert any("engine seed list" in note for note in notes)
