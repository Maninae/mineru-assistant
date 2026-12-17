"""Security scan P3: owner explanations live only where approve writes them (approvals.log + baseline);
each raw report renders them, and the FAQ no longer stores an owner section the agent could forge."""

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
REPO = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import __main__ as cli  # noqa: E402
from security_scan import scan_pipeline  # noqa: E402
from security_scan.model import CollectorResult, make_item  # noqa: E402
from security_scan.report_markdown import render_markdown  # noqa: E402
from security_scan.workspace_files import WorkspacePaths  # noqa: E402

STATE = {"value": "1"}


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """init, a change, an approve with a note, then a scan."""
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
    paths = WorkspacePaths.for_home(tmp_path / "ws")
    faq_before = paths.faq_file.read_text()
    assert cli.main(["approve", "--all", "--note", "my skill update"]) == 0
    assert paths.faq_file.read_text() == faq_before
    cli.main(["scan"])
    return paths


def test_report_renders_owner_approvals_from_the_log(workspace):
    report = json.loads(workspace.raw_path("2026-01-02", "json").read_text())
    notes = [entry["note"] for entry in report["owner_approvals"]]
    assert "my skill update" in notes and "initial baseline" in notes
    markdown = render_markdown(report)
    assert "## Owner-approved items and notes" in markdown and "my skill update" in markdown


def test_faq_template_has_no_owner_section():
    template = (REPO / "engine" / "security" / "SECURITY-FAQ.md.template").read_text()
    assert "Owner-confirmed" not in template and "## Proposed by the agent (unconfirmed)" in template
    instructions = (REPO / "engine" / "recurring" / "security-scan.md.template").read_text()
    assert "Owner-confirmed" not in instructions and "Owner-approved items and notes" in instructions
