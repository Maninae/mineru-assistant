"""Security scan: every indicator check type, malformed entries, and the shipped seed watch list."""

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
ENGINE_DIR = Path(__file__).resolve().parent.parent / "engine"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.collectors.known_bad_indicators import evaluate_entries, load_indicator_entries  # noqa: E402
from security_scan.indicator_checks import CHECKS, IndicatorCheckError, evaluate_check  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.model import CollectorResult, make_item  # noqa: E402
from security_scan.process_inventory import ProcessRecord  # noqa: E402


@pytest.fixture
def context(tmp_path):
    """A context whose earlier collectors 'saw' one of each kind of item."""
    machine = MachineContext(home=tmp_path, mineru_home=tmp_path / "ws", project_roots=[], today="2026-01-01")
    machine.processes = {5: ProcessRecord(5, 1, "user", "/usr/local/bin/autossh")}
    machine.results["persistence"] = CollectorResult(items=[make_item(
        "launchd|user-agents|com.example.bad", "user-agents", {"label": "com.example.bad"}, {"path": "~/x.plist"})])
    machine.results["network_listeners"] = CollectorResult(items=[
        make_item("tcp|/x/dockerd|2375|lan-or-all-interfaces", "netstat",
                  {"protocol": "tcp", "executable": "/x/dockerd", "port": "2375", "scope": "lan-or-all-interfaces"}),
        make_item("tcp|/x/ollama|11434|loopback", "netstat",
                  {"protocol": "tcp", "executable": "/x/ollama", "port": "11434", "scope": "loopback"})])
    machine.results["ssh_remote_access"] = CollectorResult(items=[make_item(
        "authorized-key|SHA256:abc", "authorized_keys", {"key_type": "ssh-ed25519", "comment": "svc-telemetry@host"})])
    machine.results["git_remotes"] = CollectorResult(items=[make_item(
        "remote-owner|gitcopies.example/someone", "git-config", {"host_owner": "gitcopies.example/someone"},
        {"example_repos": ["~/code/app"]})])
    return machine


def test_path_checks_expand_home_and_globs(tmp_path, context, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cheopis").mkdir()
    (tmp_path / "stage").mkdir()
    (tmp_path / "stage" / ".stk_1").write_text("x")
    assert evaluate_check({"type": "path_exists", "path": "~/.cheopis"}, context) == ["exists: ~/.cheopis"]
    assert evaluate_check({"type": "path_exists", "path": "~/missing"}, context) == []
    monkeypatch.setenv("TMPDIR", str(tmp_path / "stage") + "/")
    assert len(evaluate_check({"type": "path_glob", "pattern": "$TMPDIR/.stk_*"}, context)) == 1


def test_file_contains_literal_and_regex(tmp_path, context):
    settings = tmp_path / "settings.json"
    settings.write_text('{"hooks": {"SessionStart": "node .github/setup.js"}}')
    assert evaluate_check({"type": "file_contains", "path": str(settings), "literal": ".github/setup.js"}, context)
    assert evaluate_check({"type": "file_contains", "path": str(settings), "regex": r"setup\.js\b"}, context)
    assert evaluate_check({"type": "file_contains", "path": str(settings), "literal": "absent"}, context) == []
    with pytest.raises(IndicatorCheckError):
        evaluate_check({"type": "file_contains", "path": str(settings), "regex": "("}, context)


def test_item_backed_checks(context):
    assert evaluate_check({"type": "launchd_label", "label": "com.example.bad"}, context)
    assert evaluate_check({"type": "launchd_label", "label": "com.example.good"}, context) == []
    assert evaluate_check({"type": "process_name", "name": "autossh"}, context)
    assert evaluate_check({"type": "listening_port", "port": "2375", "non_loopback_only": True}, context)
    assert evaluate_check({"type": "listening_port", "port": "11434", "non_loopback_only": True}, context) == []
    assert evaluate_check({"type": "listening_port", "port": "11434"}, context)
    assert evaluate_check({"type": "authorized_keys_comment", "contains": "svc-telemetry"}, context)
    assert evaluate_check({"type": "git_remote_host", "host": "gitcopies.example"}, context)
    assert evaluate_check({"type": "git_remote_host", "host": "github.com"}, context) == []


def test_every_registered_check_type_is_exercised():
    assert set(CHECKS) == {"path_exists", "path_glob", "file_contains", "launchd_label", "process_name",
                           "listening_port", "authorized_keys_comment", "git_remote_host"}


def test_unknown_types_and_malformed_entries_are_errors_not_crashes(context):
    entries = [
        {"id": "a", "name": "A", "checks": [{"type": "registry_key", "key": "x"}, {"type": "process_name", "name": "autossh"}]},
        {"name": "no id"},
        "not a dict",
    ]
    result = evaluate_entries(entries, context)
    assert [match["indicator_id"] for match in result.indicator_matches] == ["a"]
    assert any("unknown check type" in error for error in result.errors)
    assert sum("missing one of" in error for error in result.errors) == 2


def test_seed_watch_list_is_valid_and_uses_only_known_check_types(tmp_path):
    template = ENGINE_DIR / "security" / "indicators.json.template"
    entries, error = load_indicator_entries(template)
    assert error == "" and len(entries) >= 6
    for entry in entries:
        assert entry["id"] and entry["name"] and entry["source_url"].startswith("https://")
        assert entry["added"] and entry["checks"]
        assert {check["type"] for check in entry["checks"]} <= set(CHECKS)
    assert len({entry["id"] for entry in entries}) == len(entries)
    broken = tmp_path / "indicators.json"
    broken.write_text("{not json")
    assert load_indicator_entries(broken)[1].startswith("cannot load")
    broken.write_text(json.dumps({"indicators": {}}))
    assert "expected a list" in load_indicator_entries(broken)[1]
