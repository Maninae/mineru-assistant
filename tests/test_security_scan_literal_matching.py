"""Security scan R5: file_contains is literal substring matching only (no regex anywhere: a hostile
pattern could hang the interpreter), and the bytes read per file are capped."""

import json
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
REPO = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import indicator_checks  # noqa: E402
from security_scan.agent_write_guard import addition_problem  # noqa: E402
from security_scan.indicator_checks import (  # noqa: E402
    MAX_INDICATOR_SCAN_BYTES,
    REQUIRED_CHECK_FIELDS,
    IndicatorCheckError,
    evaluate_check,
)
from security_scan.machine_context import MachineContext  # noqa: E402

REDOS = {"type": "file_contains", "path": "", "regex": "(x+x+)+y"}


def context():
    """An empty context."""
    return MachineContext(home=Path("/nonexistent"), mineru_home=Path("/nonexistent"), project_roots=[], today="d")


def test_regex_checks_are_refused_quickly(tmp_path):
    target = tmp_path / "redos-target.txt"
    target.write_text("x" * 40)
    started = time.monotonic()
    with pytest.raises(IndicatorCheckError):
        evaluate_check(dict(REDOS, path=str(target)), context())
    assert time.monotonic() - started < 1.0


def test_literal_matching_still_works(tmp_path):
    target = tmp_path / "settings.json"
    target.write_text('{"cmd": "node .github/setup.js"}')
    assert evaluate_check({"type": "file_contains", "path": str(target), "literal": ".github/setup.js"}, context())


def test_guard_rejects_a_regex_addition():
    entry = {"id": "redos-probe", "name": "Probe", "added": "2026-01-02", "source_url": "https://example.invalid",
             "checks": [dict(REDOS, path="/tmp/x")]}
    assert addition_problem(entry)
    assert REQUIRED_CHECK_FIELDS["file_contains"] == ("path", "literal")


def test_reads_are_capped(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(indicator_checks, "read_text_bounded",
                        lambda path, max_bytes=None: (seen.append(max_bytes), ("", ""))[1])
    target = tmp_path / "f"
    target.write_text("x")
    evaluate_check({"type": "file_contains", "path": str(target), "literal": "y"}, context())
    assert seen == [MAX_INDICATOR_SCAN_BYTES] and MAX_INDICATOR_SCAN_BYTES <= 1024 * 1024


def test_no_regex_in_the_seed_list_or_docs():
    assert "regex" not in (REPO / "engine" / "security" / "indicators.json.template").read_text()
    assert "regex" not in (REPO / "scripts" / "security_scan" / "CLAUDE.md").read_text()
    assert "regex" not in (REPO / "engine" / "recurring" / "security-scan.md.template").read_text()
