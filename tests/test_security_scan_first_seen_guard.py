"""Security scan S4 (round 6): cache/security-scan/first-seen.json is guarded like the baseline during the
agent step: read-only while the agent runs, fingerprinted in memory, restored from a hash-matched backup
and alerted when changed, with its mode put back afterwards."""

import json
import os
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_trigger_harness import make_workspace, read_or_empty, run_trigger  # noqa: E402

BACKDATE = ('ls -l "$W/cache/security-scan/first-seen.json" | cut -c1-10 > "$W/../first-seen-mode-during-agent.txt"\n'
            'chmod u+w "$W/cache/security-scan/first-seen.json"\n'
            'echo \'{"a-000000000001|0000000000000000": "2000-01-01"}\' > "$W/cache/security-scan/first-seen.json"\n')


def test_agent_change_to_first_seen_is_restored_and_alerted(tmp_path):
    workspace = make_workspace(tmp_path)
    first_seen = workspace / "cache" / "security-scan" / "first-seen.json"
    first_seen.parent.mkdir(parents=True, exist_ok=True)
    first_seen.write_text(json.dumps({"x-000000000001|1111111111111111": "2026-01-01"}))
    first_seen.chmod(0o644)
    completed = run_trigger(tmp_path, workspace, BACKDATE)
    after = first_seen.read_text()
    assert "2000-01-01" not in after, after
    assert (tmp_path / "first-seen-mode-during-agent.txt").read_text().startswith("-r--r--r--")
    assert stat.S_IMODE(os.stat(str(first_seen)).st_mode) == 0o644
    assert completed.returncode != 0
    assert "code, instructions" in read_or_empty(tmp_path / "deliveries.txt")


CREATE = ('mkdir -p "$W/cache/security-scan"\n'
          'echo \'{"a-000000000001|0000000000000000": "2000-01-01"}\' > "$W/cache/security-scan/first-seen.json"\n')


def test_first_seen_created_during_the_agent_step_is_set_aside(tmp_path):
    workspace = make_workspace(tmp_path)
    first_seen = workspace / "cache" / "security-scan" / "first-seen.json"
    completed = run_trigger(tmp_path, workspace, 'ls "$W/cache/security-scan/first-seen.json" > "$W/../existed-before.txt" 2>&1\n' + CREATE)
    assert "No such file" in (tmp_path / "existed-before.txt").read_text()
    assert not first_seen.exists()
    kept = list(workspace.glob("cache/security-scan/guard/run-*/first-seen-created-during-agent-step.json"))
    assert kept and "2000-01-01" in kept[0].read_text()
    assert completed.returncode != 0 and "code, instructions" in read_or_empty(tmp_path / "deliveries.txt")
