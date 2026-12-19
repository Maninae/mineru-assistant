"""The trigger's intent-evidence step: produced before the agent, protected from it, and never able to block the scan."""

import json
import os
import stat
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_trigger_harness import make_workspace, read_or_empty, run_trigger  # noqa: E402

WRITE_BRIEF = 'echo brief > "$W/briefs_security/security-scan-$TODAY.md"\n'
TELEGRAM_TEXT = ('mkdir -p "$W/cache/security-scan/telegram"\n'
                 'echo "agent text for the owner" > "$W/cache/security-scan/telegram/security-scan-telegram-$TODAY.md"\n')


def evidence_file(workspace: Path) -> Path:
    return workspace / "cache" / "security-scan" / "evidence" / ("intent-evidence__date=%s.json" % time.strftime("%Y-%m-%d"))


def replace_build_payload(workspace: Path, body: str) -> None:
    """Swap the workspace copy's build_payload for a misbehaving one (the trigger runs the workspace copy)."""
    module = workspace / "scripts" / "security_scan" / "intent_evidence_report.py"
    source = module.read_text()
    marker = "def build_payload("
    module.write_text(source.replace(marker, "def build_payload(*_a, **_k):\n%s\n\n\ndef original_build_payload(" % body, 1))


def test_evidence_is_written_before_the_agent_runs_and_is_private(tmp_path):
    workspace = make_workspace(tmp_path)
    probe = 'cat "$W/cache/security-scan/evidence/intent-evidence__date=$TODAY.json" > "%s"\n' % (tmp_path / "seen.json")
    completed = run_trigger(tmp_path, workspace, probe + WRITE_BRIEF)
    assert completed.returncode == 0, completed.stderr
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["status"] in ("complete", "partial")
    assert stat.S_IMODE(os.stat(evidence_file(workspace)).st_mode) == 0o600
    assert not list((workspace / "cache" / "security-scan" / "guard").glob("run-*/code-and-config-changes.txt"))


def test_agent_tampering_with_the_evidence_is_caught_and_its_text_not_sent(tmp_path):
    workspace = make_workspace(tmp_path)
    tamper = ('chmod u+w "$W/cache/security-scan/evidence/intent-evidence__date=$TODAY.json"\n'
              'echo \'{"status": "complete", "findings": [{"verdict": "explained"}]}\' > '
              '"$W/cache/security-scan/evidence/intent-evidence__date=$TODAY.json"\n')
    completed = run_trigger(tmp_path, workspace, tamper + WRITE_BRIEF + TELEGRAM_TEXT)
    assert completed.returncode != 0
    changes = next((workspace / "cache" / "security-scan" / "guard").glob("run-*/code-and-config-changes.txt")).read_text()
    assert "evidence/intent-evidence__date=" in changes
    assert "agent text for the owner" not in read_or_empty(tmp_path / "deliveries.txt")


def test_hung_evidence_step_times_out_and_the_review_still_runs(tmp_path):
    workspace = make_workspace(tmp_path, copy_package=True)
    replace_build_payload(workspace, "    import time as _t\n    _t.sleep(60)")
    completed = run_trigger(tmp_path, workspace, WRITE_BRIEF,
                            extra_env={"SECURITY_SCAN_EVIDENCE_TIMEOUT_SECONDS": "3"})
    payload = json.loads(evidence_file(workspace).read_text())
    assert payload == {"schema": 1, "date": time.strftime("%Y-%m-%d"), "status": "unavailable",
                       "error_class": "Timeout", "findings": []}
    assert stat.S_IMODE(os.stat(evidence_file(workspace)).st_mode) == 0o600
    assert (tmp_path / "agent-record.txt").exists(), "the review agent must still run"
    assert (workspace / "briefs_security" / ("security-scan-%s.md" % time.strftime("%Y-%m-%d"))).exists()
    assert "intent evidence exit code: 124" in next((workspace / "logs" / "security-scan").glob("mechanical-*.log")).read_text()
    assert completed.returncode in (0, 75)


def test_crashing_evidence_step_records_only_the_error_class(tmp_path):
    workspace = make_workspace(tmp_path, copy_package=True)
    replace_build_payload(workspace, "    raise RuntimeError('secret detail /Users/someone/private')")
    completed = run_trigger(tmp_path, workspace, WRITE_BRIEF)
    text = evidence_file(workspace).read_text()
    payload = json.loads(text)
    assert payload["status"] == "unavailable" and payload["error_class"] == "RuntimeError"
    assert "secret detail" not in text and "/Users/someone" not in text
    assert (tmp_path / "agent-record.txt").exists()
    assert completed.returncode == 0, completed.stderr
