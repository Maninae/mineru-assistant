"""Security scan R9: inspect never opens a FIFO, device, or symlink target; hashing is capped; inspect and
check-indicators each finish within a hard overall deadline."""

import os
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import __main__ as cli  # noqa: E402
from security_scan import investigation, live_indicator_check  # noqa: E402
from security_scan.model import FindingKind, SeverityHint, make_finding  # noqa: E402
from security_scan.workspace_files import WorkspacePaths, write_json_atomically  # noqa: E402

TODAY = "2026-01-02"


def write_report(paths, *targets):
    """Today's raw report with one finding naming the given paths."""
    finding = make_finding(FindingKind.ADDED, "processes", "x|%s" % targets[0], SeverityHint.HIGH, "s",
                           {"info": {"example_locations": [str(target) for target in targets]}})
    finding.update({"first_seen": TODAY, "status": "new"})
    write_json_atomically(paths.raw_path(TODAY, "json"), {"date": TODAY, "findings": [finding], "collector_errors": []})
    return finding["id"]


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """Fixed date, tmp workspace."""
    monkeypatch.setattr(cli, "today_text", lambda: TODAY)
    monkeypatch.setenv("MINERU_HOME", str(tmp_path / "ws"))
    return WorkspacePaths.for_home(tmp_path / "ws")


def test_fifo_and_dev_zero_are_described_not_opened(workspace, tmp_path, capsys):
    fifo = tmp_path / "pipe"
    os.mkfifo(str(fifo))
    finding = write_report(workspace, fifo, Path("/dev/zero"))
    started = time.monotonic()
    assert cli.main(["inspect", finding]) == 0
    assert time.monotonic() - started < 10
    output = capsys.readouterr().out
    assert "type fifo" in output and "type device" in output and "sha256 " not in output


def test_symlink_is_reported_by_its_link_text_only(workspace, tmp_path, capsys):
    (tmp_path / "link").symlink_to("/dev/zero")
    finding = write_report(workspace, tmp_path / "link")
    assert cli.main(["inspect", finding]) == 0
    output = capsys.readouterr().out
    assert "symlink target: /dev/zero" in output and "sha256 " not in output


def test_hashing_is_capped(workspace, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(investigation, "MAX_INSPECT_HASH_BYTES", 1024)
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 4096)
    finding = write_report(workspace, big)
    assert cli.main(["inspect", finding]) == 0
    assert "first 1024 bytes" in capsys.readouterr().out


def test_inspect_and_check_indicators_have_hard_deadlines(workspace, tmp_path, monkeypatch, capsys):
    target = tmp_path / "f"
    target.write_text("x")
    finding = write_report(workspace, target)
    monkeypatch.setattr(cli, "INSPECT_DEADLINE_SECONDS", 1)
    monkeypatch.setattr(cli, "CHECK_INDICATORS_DEADLINE_SECONDS", 1)
    monkeypatch.setattr(investigation, "process_facts", lambda path: time.sleep(30) or [])
    monkeypatch.setattr(cli, "check_indicators_now", lambda *args, **kwargs: time.sleep(30) or [])
    for argv in (["inspect", finding], ["check-indicators"]):
        started = time.monotonic()
        assert cli.main(argv) == 1
        assert time.monotonic() - started < 5
