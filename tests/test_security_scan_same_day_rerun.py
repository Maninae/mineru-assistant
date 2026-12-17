"""Security scan S1 (round 6): a same-day re-run with a silent agent is a failure, not a repeat of the
earlier run's "all clear". Before the agent starts, the trigger moves today's existing brief and
Telegram text into the run's guard folder (kept), and the success check expects today's exact brief name.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_trigger_harness import make_workspace, read_or_empty, run_trigger  # noqa: E402

FIRST_RUN = ('echo "first brief" > "$W/briefs_security/security-scan-$TODAY.md"\n'
             'mkdir -p "$W/cache/security-scan/telegram"\n'
             'echo "ALL CLEAR from the first run" > "$W/cache/security-scan/telegram/security-scan-telegram-$TODAY.md"\n')


def test_silent_second_run_exits_64_alerts_and_sends_no_old_all_clear(tmp_path):
    workspace = make_workspace(tmp_path)
    first = run_trigger(tmp_path, workspace, FIRST_RUN)
    assert "ALL CLEAR from the first run" in read_or_empty(tmp_path / "deliveries.txt"), first.stdout
    (tmp_path / "deliveries.txt").write_text("")
    second = run_trigger(tmp_path, workspace, "true\n")
    delivered = read_or_empty(tmp_path / "deliveries.txt")
    assert second.returncode == 64, second.stdout
    assert "RAW:" in delivered and "ALL CLEAR" not in delivered
    kept = [path.read_text() for path in workspace.glob("cache/security-scan/guard/run-*/previous-*")]
    assert any("first brief" in text for text in kept) and any("ALL CLEAR" in text for text in kept)


def test_agent_text_without_a_brief_is_not_delivered(tmp_path):
    workspace = make_workspace(tmp_path)
    text_only = ('mkdir -p "$W/cache/security-scan/telegram"\n'
                 'echo "ALL CLEAR without a brief" > "$W/cache/security-scan/telegram/security-scan-telegram-$TODAY.md"\n')
    completed = run_trigger(tmp_path, workspace, text_only)
    delivered = read_or_empty(tmp_path / "deliveries.txt")
    assert completed.returncode == 64
    assert "ALL CLEAR" not in delivered
    assert "RAW:" in delivered and "needs attention" in delivered
