"""Security scan N1: the scan fits its trigger ceiling; a slow scan still writes a partial report."""

import re
import sys
import time
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import collectors, config, scan_pipeline  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.model import CollectorResult, make_item  # noqa: E402
from security_scan.workspace_files import WorkspacePaths  # noqa: E402

TRIGGER = (SCRIPTS_DIR / "trigger-security-scan-claude-code.sh").read_text()


def test_total_budget_and_reserve_fit_inside_the_trigger_step_ceiling():
    ceiling = int(re.search(r"SECURITY_SCAN_STEP_TIMEOUT_SECONDS=(\d+)", TRIGGER).group(1))
    assert "run_with_timeout \"$SECURITY_SCAN_STEP_TIMEOUT_SECONDS\"" in TRIGGER
    assert config.SCAN_TOTAL_BUDGET_SECONDS + config.SCAN_REPORT_RESERVE_SECONDS < ceiling
    assert all(deadline <= config.SCAN_TOTAL_BUDGET_SECONDS for _name, _collect, deadline in collectors.registered_collectors())


def slow(context):
    """Takes longer than the whole budget."""
    time.sleep(3)
    return CollectorResult()


def quick(context):
    """Would succeed if it ran."""
    return CollectorResult(items=[make_item("x", "s", {"v": 1})])


def test_exhausted_budget_skips_the_rest_and_still_writes_the_report(tmp_path, monkeypatch):
    monkeypatch.setattr(scan_pipeline, "build_context", lambda context, max_depth: {"fake": 0.0})
    monkeypatch.setattr(scan_pipeline.collectors, "registered_collectors",
                        lambda: [("slow", slow, 30), ("quick", quick, 30)])
    monkeypatch.setattr(scan_pipeline, "prune_dated_files", lambda directory, prefix, keep: [])
    monkeypatch.setattr(scan_pipeline, "SCAN_TOTAL_BUDGET_SECONDS", 1.0)
    monkeypatch.setattr(scan_pipeline, "SCAN_REPORT_RESERVE_SECONDS", 0.0)
    paths = WorkspacePaths.for_home(tmp_path / "ws")
    context = MachineContext(home=tmp_path, mineru_home=tmp_path / "ws", project_roots=[], today="2026-01-02")
    scan_pipeline.run_init(paths, context, 1, "initial")
    started = time.monotonic()
    context = MachineContext(home=tmp_path, mineru_home=tmp_path / "ws", project_roots=[], today="2026-01-02")
    report, _code = scan_pipeline.run_scan(paths, context, 1)
    assert time.monotonic() - started < 2.5
    errors = " ".join(finding["summary"] for finding in report["collector_errors"])
    assert "slow" in errors and "quick: skipped" in errors and "budget" in errors
    assert paths.raw_path("2026-01-02", "md").is_file()
