"""Security scan P2: every engine-seed indicator id must be in the workspace watch list; a missing one is
critical, and the seed checks run from memory regardless (an emptied list cannot blind the scan)."""

import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.collectors.known_bad_indicators import make_collector  # noqa: E402
from security_scan.config import INDICATORS_TEMPLATE  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402


def run(tmp_path, monkeypatch, document):
    """Evaluate a workspace watch list with HOME pointed at tmp_path."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cheopis").mkdir(exist_ok=True)
    workspace_list = tmp_path / "indicators.json"
    workspace_list.write_text(json.dumps(document))
    context = MachineContext(home=tmp_path, mineru_home=tmp_path, project_roots=[], today="2026-01-02")
    return make_collector(workspace_list)(context)


def seed_ids():
    """Ids in the shipped seed list."""
    return {entry["id"] for entry in json.loads(INDICATORS_TEMPLATE.read_text())["indicators"]}


def test_emptied_watch_list_is_critical_and_seeds_still_match(tmp_path, monkeypatch):
    result = run(tmp_path, monkeypatch, {"indicators": []})
    missing = {violation["subject"].split("|")[0] for violation in result.violations if violation["rule"] == "seed_indicator_missing"}
    assert missing == seed_ids()
    assert all(violation["severity_hint"] == "critical" for violation in result.violations)
    assert "ai-hulud-2026-12" in {match["indicator_id"] for match in result.indicator_matches}


def test_one_dropped_seed_is_reported(tmp_path, monkeypatch):
    seeds = json.loads(INDICATORS_TEMPLATE.read_text())["indicators"]
    result = run(tmp_path, monkeypatch, {"indicators": seeds[1:]})
    rules = [violation["subject"] for violation in result.violations if violation["rule"] == "seed_indicator_missing"]
    assert len(rules) == 1 and rules[0].startswith(seeds[0]["id"] + "|")


def test_complete_list_has_no_seed_violation(tmp_path, monkeypatch):
    seeds = json.loads(INDICATORS_TEMPLATE.read_text())["indicators"]
    result = run(tmp_path, monkeypatch, {"indicators": seeds})
    assert [violation for violation in result.violations if violation["rule"] == "seed_indicator_missing"] == []
