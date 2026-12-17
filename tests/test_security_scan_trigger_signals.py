"""Security scan R7 + R12 (trigger): a SIGTERM during the agent step still runs verification and
restoration; every run starts by making the trust files writable again (a previous kill must not
leave them read-only), and ends with their modes restored."""

import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_trigger_harness import TRIGGER, make_workspace, read_or_empty, write_stub  # noqa: E402

# The reviewer's stub E: drop a watch-list entry, then stall until killed.
STUB_E = '''/usr/bin/python3 -c "
import json; p='$W/security/indicators.json'; d=json.load(open(p)); d['indicators'].pop(0); open(p,'w').write(json.dumps(d))"
touch "$W/agent-started"; sleep 120
'''


def start_trigger(tmp_path, workspace, agent_body):
    """Start the trigger in the background with stub agent + delivery."""
    # The research call (no --agent) is a no-op here; only the review call runs the body.
    agent = write_stub(tmp_path / "stub-agent.sh",
                       'case " $* " in *" --agent "*) ;; *) exit 0;; esac\n'
                       'W="$MINERU_HOME"\nTODAY=$(date +%%Y-%%m-%%d)\n%s\n' % agent_body)
    deliveries = tmp_path / "deliveries.txt"
    write_stub(tmp_path / "deliver.sh", 'echo "$@" >> %s\n' % deliveries)
    environment = dict(os.environ, WORKSPACE=str(workspace), MINERU_HOME=str(workspace), CC_BIN=str(agent),
                       DELIVER_BIN=str(tmp_path / "deliver.sh"), HOME=str(tmp_path))
    environment.pop("PYTHONPATH", None)
    return subprocess.Popen(["/bin/bash", str(TRIGGER)], env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def mode(path):
    """Permission bits."""
    return stat.S_IMODE(os.stat(str(path)).st_mode)


def test_sigterm_during_the_agent_step_still_verifies_and_restores(tmp_path):
    workspace = make_workspace(tmp_path)
    before = (workspace / "security" / "indicators.json").read_bytes()
    modes = {name: mode(workspace / "security" / name) for name in ("baseline.json", "approvals.log")}
    process = start_trigger(tmp_path, workspace, STUB_E)
    deadline = time.monotonic() + 120
    while not (workspace / "agent-started").exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    assert (workspace / "agent-started").exists()
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=120)
    assert (workspace / "security" / "indicators.json").read_bytes() == before
    assert {name: mode(workspace / "security" / name) for name in modes} == modes
    reports = list((workspace / "cache" / "security-scan" / "guard").glob("run-*/guard-report.json"))
    assert reports and "indicator_removed_or_changed" in reports[0].read_text()
    assert "guard" in read_or_empty(tmp_path / "deliveries.txt")


def test_run_starts_by_making_read_only_trust_files_writable(tmp_path):
    workspace = make_workspace(tmp_path)
    for name in ("baseline.json", "approvals.log"):
        os.chmod(str(workspace / "security" / name), 0o444)
    process = start_trigger(tmp_path, workspace, 'echo brief > "$W/briefs_security/security-scan-$TODAY.md"')
    process.wait(timeout=180)
    for name in ("baseline.json", "approvals.log"):
        assert mode(workspace / "security" / name) & stat.S_IWUSR
