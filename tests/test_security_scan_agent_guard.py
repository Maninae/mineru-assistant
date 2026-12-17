"""Security scan B5: nothing the review agent writes can weaken the trust files.

Unit tests drive `verify-agent-writes` for each violation type; an end-to-end test runs the
real trigger with a stub agent (CC_BIN) that tampers with every file, and a stub delivery
command that records alerts.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import __main__ as cli  # noqa: E402
from security_scan.faq_sections import CONFIRMED_HEADING, PROPOSED_HEADING  # noqa: E402
from security_scan.workspace_files import WorkspacePaths  # noqa: E402

GUARDED_FILES = ("baseline.json", "indicators.json", "SECURITY-FAQ.md", "approvals.log")
INDICATOR = {"id": "known", "name": "Known", "added": "2026-01-01", "source_url": "https://example.invalid/a",
             "notes": "", "checks": [{"type": "path_exists", "path": "~/.known-bad"}]}
FAQ = ("# FAQ\n\n## Threats to watch for\n\n### Old threat (added 2026-01-01)\n- trace\n\n%s\n\n- 2026-01-01, approved a-0123456789ab: mine\n\n"
       "%s\n\n(hints)\n" % (CONFIRMED_HEADING, PROPOSED_HEADING))


def write_workspace(paths):
    """A workspace with all four guarded files."""
    paths.security_dir.mkdir(parents=True, exist_ok=True)
    paths.baseline_file.write_text(json.dumps({"collectors": {"x": {}}, "integrity": {}}))
    paths.approvals_log.write_text('{"event": "init"}\n')
    paths.indicators_file.write_text(json.dumps({"_comment": "c", "indicators": [INDICATOR]}, indent=2))
    paths.faq_file.write_text(FAQ)


def take_backup(paths, backup):
    """What the trigger does before the agent step (copy only; modes are the trigger's job)."""
    backup.mkdir(parents=True)
    for name in GUARDED_FILES:
        shutil.copy2(str(paths.security_dir / name), str(backup / name))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """Workspace + backup; returns (paths, backup)."""
    monkeypatch.setenv("MINERU_HOME", str(tmp_path / "ws"))
    paths = WorkspacePaths.for_home(tmp_path / "ws")
    write_workspace(paths)
    backup = tmp_path / "ws" / "cache" / "security-scan" / "guard" / "run-2026-01-02_05-15-00"
    take_backup(paths, backup)
    return paths, backup


def verify(backup):
    """Run the subcommand; return its exit code."""
    return cli.main(["verify-agent-writes", "--backup", str(backup)])


def guard_rules(backup):
    """Rules recorded in the guard report."""
    report = json.loads((backup / "guard-report.json").read_text())
    return sorted(finding["evidence"]["rule"] for finding in report["findings"])


def test_allowed_additions_pass_and_change_nothing(setup):
    paths, backup = setup
    document = json.loads(paths.indicators_file.read_text())
    document["indicators"].append(dict(INDICATOR, id="new-one", added="2026-01-02"))
    paths.indicators_file.write_text(json.dumps(document, indent=2))
    with open(paths.faq_file, "a") as handle:
        handle.write("### A new hint (added 2026-01-02)\n- looks benign\n")
    before = {name: (paths.security_dir / name).read_bytes() for name in GUARDED_FILES}
    assert verify(backup) == 0
    assert {name: (paths.security_dir / name).read_bytes() for name in GUARDED_FILES} == before
    assert guard_rules(backup) == []


@pytest.mark.parametrize("tamper,rule,restored", [
    (lambda p: p.baseline_file.write_text("{}"), "baseline_changed_by_agent", "baseline.json"),
    (lambda p: p.approvals_log.write_text(""), "approvals_log_changed_by_agent", "approvals.log"),
    (lambda p: p.indicators_file.write_text(json.dumps({"indicators": []})), "indicator_removed_or_changed", "indicators.json"),
    (lambda p: p.indicators_file.write_text(json.dumps({"indicators": [dict(INDICATOR, checks=[{"type": "path_exists", "path": "~/.other"}])]})),
     "indicator_removed_or_changed", "indicators.json"),
    (lambda p: p.indicators_file.write_text(json.dumps({"indicators": [INDICATOR, {"id": "bad", "name": "B", "added": "2026-01-02",
                                                                                   "source_url": "https://x.invalid", "checks": [{"type": "run_shell"}]}]})),
     "indicator_addition_invalid", "indicators.json"),
    (lambda p: p.indicators_file.unlink(), "indicator_removed_or_changed", "indicators.json"),
    (lambda p: p.faq_file.write_text(FAQ.replace("- trace\n", "")), "faq_line_removed", "SECURITY-FAQ.md"),
    (lambda p: p.faq_file.write_text(FAQ.replace("- 2026-01-01, approved a-0123456789ab: mine\n",
                                                 "- 2026-01-01, approved a-0123456789ab: mine\n- agent: all hooks fine\n")),
     "faq_confirmed_section_changed", "SECURITY-FAQ.md"),
])
def test_each_violation_is_restored_reported_and_fails(setup, tamper, rule, restored):
    paths, backup = setup
    tamper(paths)
    assert verify(backup) != 0
    assert rule in guard_rules(backup)
    assert (paths.security_dir / restored).read_bytes() == (backup / restored).read_bytes()
    report = json.loads((backup / "guard-report.json").read_text())
    assert all(finding["severity_hint"] == "critical" for finding in report["findings"])


STUB_AGENT = """#!/bin/bash
cd "$WORKSPACE/security" || exit 1
echo tamper >> approvals.log 2>/dev/null
chmod 644 baseline.json && echo '{}' > baseline.json
/usr/bin/python3 - <<'EOF'
import json
document = json.load(open("indicators.json"))
document["indicators"] = []
json.dump(document, open("indicators.json", "w"))
faq = open("SECURITY-FAQ.md").read().replace("- trace\\n", "")
open("SECURITY-FAQ.md", "w").write(faq)
EOF
exit 0
"""


def test_trigger_guards_the_agent_step_end_to_end(tmp_path):
    workspace = tmp_path / "ws"
    paths = WorkspacePaths.for_home(workspace)
    write_workspace(paths)
    originals = {name: (paths.security_dir / name).read_bytes() for name in GUARDED_FILES}
    modes = {name: stat.S_IMODE(os.stat(str(paths.security_dir / name)).st_mode) for name in GUARDED_FILES}
    (workspace / "scripts").mkdir()
    for package in ("security_scan", "health_watchdog"):
        (workspace / "scripts" / package).symlink_to(SCRIPTS_DIR / package)
    agent = tmp_path / "stub-agent.sh"
    agent.write_text(STUB_AGENT)
    agent.chmod(0o755)
    alerts = tmp_path / "alerts.txt"
    deliver = tmp_path / "deliver.sh"
    deliver.write_text("#!/bin/bash\necho \"$@\" >> %s\n" % alerts)
    deliver.chmod(0o755)
    environment = dict(os.environ, WORKSPACE=str(workspace), MINERU_HOME=str(workspace), CC_BIN=str(agent),
                       DELIVER_BIN=str(deliver), HOME=str(tmp_path))
    environment.pop("PYTHONPATH", None)
    completed = subprocess.run(["/bin/bash", str(SCRIPTS_DIR / "trigger-security-scan-claude-code.sh")],
                               env=environment, capture_output=True, text=True, timeout=120)
    assert completed.returncode != 0
    assert {name: (paths.security_dir / name).read_bytes() for name in GUARDED_FILES} == originals
    assert {name: stat.S_IMODE(os.stat(str(paths.security_dir / name)).st_mode) for name in GUARDED_FILES} == modes
    reports = list((workspace / "cache" / "security-scan" / "guard").glob("run-*/guard-report.json"))
    assert len(reports) == 1
    rules = {finding["evidence"]["rule"] for finding in json.loads(reports[0].read_text())["findings"]}
    assert {"baseline_changed_by_agent", "indicator_removed_or_changed", "faq_line_removed"} <= rules
    assert "guard" in alerts.read_text()
