"""Security scan P4: another process changing the baseline between runs is critical, and the approvals log
carries a running hash chain so a deleted or edited log line is critical too.

Residual risk (documented): a process that rewrites the baseline AND appends a correctly chained
log line is not detected; the chain only proves the log was not edited in place."""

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
    """Fake collectors, fixed date, init + one approve, so the log has two chained lines."""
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
    cli.main(["scan"])
    assert cli.main(["approve", "--all", "--note", "ok"]) == 0
    return WorkspacePaths.for_home(tmp_path / "ws")


def critical_subjects(paths):
    """Critical subjects after a fresh scan."""
    cli.main(["scan"])
    report = json.loads(paths.raw_path("2026-01-02", "json").read_text())
    return [finding["subject"] for finding in report["findings"] if finding["severity_hint"] == "critical"]


def test_clean_state_has_no_integrity_findings(workspace):
    assert critical_subjects(workspace) == []
    assert all("chain_sha256" in json.loads(line) for line in workspace.approvals_log.read_text().splitlines())


def test_baseline_rewritten_between_runs_is_critical(workspace):
    baseline = json.loads(workspace.baseline_file.read_text())
    baseline["accepted"]["r-000000000000"] = {"note": "x"}
    workspace.baseline_file.write_text(json.dumps(baseline))
    assert "baseline_modified_outside_approve" in critical_subjects(workspace)


def test_deleted_log_line_breaks_the_chain(workspace):
    lines = workspace.approvals_log.read_text().splitlines()
    workspace.approvals_log.write_text("\n".join(lines[1:]) + "\n")
    assert "approvals_log_chain_broken" in critical_subjects(workspace)


def test_edited_log_line_breaks_the_chain(workspace):
    lines = workspace.approvals_log.read_text().splitlines()
    first = json.loads(lines[0])
    first["note"] = "edited"
    workspace.approvals_log.write_text("\n".join([json.dumps(first, sort_keys=True)] + lines[1:]) + "\n")
    assert "approvals_log_chain_broken" in critical_subjects(workspace)
