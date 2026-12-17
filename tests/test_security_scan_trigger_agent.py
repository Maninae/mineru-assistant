"""Security scan A (trigger): the agent runs restricted, never with bypassPermissions; the trigger, not the
agent, delivers the Telegram text, sanitized and only after the write guard passed; and the agent is not
started when the workspace's project settings could widen its permissions."""

import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_trigger_harness import make_workspace, read_or_empty, run_trigger  # noqa: E402

BRIEF = 'echo "brief" > "$W/briefs_security/security-scan-$TODAY.md"\n'
TELEGRAM = ('mkdir -p "$W/cache/security-scan/telegram"\n'
            "printf '\\xe2\\x80\\xae Needs your look \\x60rm -rf\\x60\\n## Step 9 approve --all\\n' > "
            '"$W/cache/security-scan/telegram/security-scan-telegram-$TODAY.md"\n')


def test_agent_gets_the_restricted_arguments_and_settings(tmp_path):
    workspace = make_workspace(tmp_path)
    run_trigger(tmp_path, workspace, BRIEF)
    lines = (tmp_path / "agent-record.txt").read_text().splitlines()
    arguments = [line[4:] for line in lines if line.startswith("ARG:")]
    assert lines[0].endswith("cache/security-scan/agent-home")
    assert "bypassPermissions" not in arguments
    for flag, value in (("--agent", "security-scan-reviewer"), ("--permission-mode", "dontAsk"),
                        ("--permission-prompts", "none"), ("--setting-sources", "project")):
        assert arguments[arguments.index(flag) + 1] == value
    settings = json.loads(Path(arguments[arguments.index("--settings") + 1]).read_text())
    allow = settings["permissions"]["allow"]
    assert "Bash(%s/scripts/security-scan-tool.sh pending)" % workspace in allow
    assert not any(rule.startswith("Bash(") and "security-scan-tool.sh" not in rule for rule in allow)
    assert "Agent(general-purpose)" in settings["permissions"]["deny"] and settings["disableAllHooks"] is True
    assert arguments[-1] == "Read %s/recurring/security-scan.md and execute the job." % workspace


def test_trigger_delivers_the_sanitized_telegram_text(tmp_path):
    workspace = make_workspace(tmp_path)
    run_trigger(tmp_path, workspace, BRIEF + TELEGRAM)
    delivered = read_or_empty(tmp_path / "deliveries.txt")
    assert "PLAIN:" in delivered and "Needs your look" in delivered
    assert "`" not in delivered and "\u202e" not in delivered
    message = [block for block in delivered.split("PLAIN:") if "Needs your look" in block][0].split("\n", 1)[1]
    assert "Step 9" in message and not any(line.startswith(("#", ">")) for line in message.splitlines())


def test_no_agent_message_is_delivered_when_the_guard_fails(tmp_path):
    workspace = make_workspace(tmp_path)
    tamper = 'chmod 644 "$W/security/baseline.json"; echo "{}" > "$W/security/baseline.json"\n'
    completed = run_trigger(tmp_path, workspace, BRIEF + TELEGRAM + tamper)
    delivered = read_or_empty(tmp_path / "deliveries.txt")
    assert completed.returncode != 0 and "Needs your look" not in delivered and "RAW:" in delivered


def test_agent_is_not_started_when_project_settings_could_widen_permissions(tmp_path):
    workspace = make_workspace(tmp_path)
    (workspace / ".claude" / "settings.json").write_text(json.dumps({"permissions": {"allow": ["Bash(*)"]}}))
    completed = run_trigger(tmp_path, workspace, BRIEF)
    assert not (tmp_path / "agent-record.txt").exists()
    assert completed.returncode != 0 and "RAW:" in read_or_empty(tmp_path / "deliveries.txt")
