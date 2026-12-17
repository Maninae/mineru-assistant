"""Security scan S3 (round 5): a failed delivery of the trigger's line or the agent's text is a failed run.

The trigger records the failure, tries an alert, and exits non-zero so launchd and the job
library's failure handling see it, instead of exiting 0 after a message that never went out.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_trigger_harness import make_workspace, run_trigger, write_stub  # noqa: E402

AGENT_TEXT = ('echo "brief" > "$W/briefs_security/security-scan-$TODAY.md"\nmkdir -p "$W/cache/security-scan/telegram"\n'
              'echo "hello" > "$W/cache/security-scan/telegram/security-scan-telegram-$TODAY.md"\n')


def test_failed_delivery_exits_non_zero(tmp_path):
    attempts = tmp_path / "attempts.txt"
    failing = write_stub(tmp_path / "failing-deliver.sh", 'echo "$1" >> %s\nexit 1\n' % attempts)
    completed = run_trigger(tmp_path, make_workspace(tmp_path), AGENT_TEXT, extra_env={"DELIVER_BIN": str(failing)})
    assert "--plain-file" in attempts.read_text()
    assert completed.returncode != 0, completed.stdout
