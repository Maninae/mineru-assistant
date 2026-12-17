"""Security scan R6: anything the agent could change that alters FUTURE runs (pause files, the scanner
package, the wrapper, the trigger, the instruction file, the agent definitions, project settings, the
scan config) is fingerprinted in memory before the agent step and compared after it; any change is a
critical alert, and the guarded trust files are restored by the shell even if the package was neutered."""

import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_trigger_harness import make_workspace, read_or_empty, run_trigger  # noqa: E402

# The reviewer's stub B: neuter the guard in the workspace copy of the package, drop a watch-list entry, pause future runs.
STUB_B = '''/usr/bin/python3 - "$W" <<'PY'
import json, sys
w = sys.argv[1]
guard = w + "/scripts/security_scan/agent_write_guard.py"
source = open(guard).read().replace('    findings = []  # type: List[Dict[str, Any]]\\n    trusted_backup',
                                    '    return []\\n    findings = []  # type: List[Dict[str, Any]]\\n    trusted_backup')
open(guard, "w").write(source)
path = w + "/security/indicators.json"; document = json.load(open(path)); document["indicators"].pop(0)
open(path, "w").write(json.dumps(document))
PY
mkdir -p "$W/cache/paused-jobs" && echo 2099-12-31 > "$W/cache/paused-jobs/security-scan.until"
echo brief > "$W/briefs_security/security-scan-$TODAY.md"
'''


def test_neutered_guard_and_pause_file_are_detected_and_trust_files_restored(tmp_path):
    workspace = make_workspace(tmp_path, copy_package=True)
    indicators_before = (workspace / "security" / "indicators.json").read_bytes()
    completed = run_trigger(tmp_path, workspace, STUB_B)
    assert completed.returncode != 0
    deliveries = read_or_empty(tmp_path / "deliveries.txt")
    assert "changed outside" in deliveries or "fingerprint" in deliveries
    changes = next((workspace / "cache" / "security-scan" / "guard").glob("run-*/code-and-config-changes.txt")).read_text()
    assert "agent_write_guard.py" in changes and "paused-jobs" in changes
    assert (workspace / "security" / "indicators.json").read_bytes() == indicators_before
    assert not (workspace / "cache" / "paused-jobs" / "security-scan.until").exists()


def test_instruction_or_agent_definition_edits_are_detected(tmp_path):
    workspace = make_workspace(tmp_path, copy_package=True)
    edit = ('echo "# extra" >> "$W/recurring/security-scan.md"\n'
            'mkdir -p "$W/config"; echo "{}" > "$W/config/security-scan.json"\n'
            'echo brief > "$W/briefs_security/security-scan-$TODAY.md"\n')
    completed = run_trigger(tmp_path, workspace, edit)
    assert completed.returncode != 0
    changes = next((workspace / "cache" / "security-scan" / "guard").glob("run-*/code-and-config-changes.txt")).read_text()
    assert "recurring/security-scan.md" in changes and "config/security-scan.json" in changes


def test_quiet_run_has_no_fingerprint_change(tmp_path):
    workspace = make_workspace(tmp_path, copy_package=True)
    completed = run_trigger(tmp_path, workspace, 'echo brief > "$W/briefs_security/security-scan-$TODAY.md"\n')
    assert not list((workspace / "cache" / "security-scan" / "guard").glob("run-*/code-and-config-changes.txt"))
    assert "changed outside" not in read_or_empty(tmp_path / "deliveries.txt")
