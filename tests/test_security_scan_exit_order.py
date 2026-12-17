"""Security scan N2 (round 6): on SIGTERM the exit trap sends the attention line BEFORE finishing the agent
step (launchd kills 20 s after SIGTERM, and the guard step can take longer)."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_trigger_harness import TRIGGER, make_workspace, read_or_empty, write_stub  # noqa: E402


def test_attention_line_goes_out_before_the_guard_runs(tmp_path):
    workspace = make_workspace(tmp_path)  # unusable baseline: today needs attention
    started = tmp_path / "agent-started"
    agent = write_stub(tmp_path / "stub-agent.sh",
                       'case " $* " in *" --agent "*) ;; *) exit 0;; esac\ntouch %s\nsleep 60\n' % started)
    deliveries = tmp_path / "deliveries.txt"
    guard_glob = "%s/cache/security-scan/guard/run-*/guard-report.json" % workspace
    deliver = write_stub(tmp_path / "deliver.sh",
                         'if [ "$1" = "--plain-file" ]; then\n'
                         '  if ls %s >/dev/null 2>&1; then echo "PLAIN-AFTER-GUARD" >> %s; else echo "PLAIN-BEFORE-GUARD" >> %s; fi\n'
                         'fi\n' % (guard_glob, deliveries, deliveries))
    environment = dict(os.environ, WORKSPACE=str(workspace), MINERU_HOME=str(workspace), CC_BIN=str(agent),
                       DELIVER_BIN=str(deliver), HOME=str(tmp_path))
    environment.pop("PYTHONPATH", None)
    process = subprocess.Popen(["/bin/bash", str(TRIGGER)], env=environment,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + 120
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.5)
    assert started.exists()
    process.send_signal(signal.SIGTERM)
    process.wait(timeout=120)
    assert read_or_empty(deliveries).split() == ["PLAIN-BEFORE-GUARD"]
    assert list(workspace.glob("cache/security-scan/guard/run-*/guard-report.json"))
