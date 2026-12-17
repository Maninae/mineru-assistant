"""Security scan N4: the EXIT trap (which sends the trigger's own line) is installed before the research
step, so a kill while research runs still delivers the attention line."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_trigger_harness import TRIGGER, make_workspace, read_or_empty, write_stub  # noqa: E402


def test_sigterm_during_research_still_sends_the_attention_line(tmp_path):
    workspace = make_workspace(tmp_path)  # unusable baseline: today needs attention
    started = tmp_path / "research-started"
    agent = write_stub(tmp_path / "stub-agent.sh",
                       'case " $* " in *" --agent "*) exit 0;; esac\ntouch %s\nsleep 60\n' % started)
    deliveries = tmp_path / "deliveries.txt"
    deliver = write_stub(tmp_path / "deliver.sh",
                         'if [ "$1" = "--plain-file" ]; then echo "PLAIN:$2" >> %s; cat "$2" >> %s; else echo "$*" >> %s; fi\n'
                         % (deliveries, deliveries, deliveries))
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
    process.wait(timeout=60)
    delivered = read_or_empty(deliveries)
    assert "PLAIN:" in delivered and "needs attention" in delivered, delivered
    assert process.returncode != 0
