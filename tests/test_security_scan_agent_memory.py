"""Security scan S3: the review agent cannot persist anything through Claude Code's auto memory.

- The --settings turn auto memory off and deny Edit/Write (and Read) under the user's ~/.claude/.
- The trigger also sets CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 for the agent invocation only.
- An existing memory folder for the agent's working folder is a reason not to start the agent.
"""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan.agent_permissions import (  # noqa: E402
    agent_home_path,
    agent_memory_folder,
    agent_settings,
    environment_problems,
)
from security_scan_trigger_harness import make_workspace, read_or_empty, run_trigger  # noqa: E402


def test_settings_disable_auto_memory_and_deny_the_user_claude_folder(tmp_path):
    settings = agent_settings(tmp_path / "ws", "2026-01-02", tmp_path / "home")
    assert settings["autoMemoryEnabled"] is False
    deny = settings["permissions"]["deny"]
    assert "Edit(/%s/.claude/**)" % (tmp_path / "home") in deny
    assert "Read(/%s/.claude/**)" % (tmp_path / "home") in deny


def test_memory_folder_slug_matches_claude_code():
    # Claude Code's slug: every character outside [A-Za-z0-9] becomes '-'.
    folder = agent_memory_folder(Path("/Users/someone/scratch/x-2026_12/ws"), Path("/Users/someone"))
    assert folder == Path("/Users/someone/.claude/projects/-Users-someone-scratch-x-2026-12-ws-cache-security-scan-agent-home/memory")
    assert agent_home_path(Path("/w")) == Path("/w/cache/security-scan/agent-home")


def test_existing_memory_folder_refuses_the_agent(tmp_path):
    workspace = make_workspace(tmp_path)
    assert environment_problems(workspace, tmp_path) == []
    agent_memory_folder(workspace, tmp_path).mkdir(parents=True)
    assert any("memory" in problem for problem in environment_problems(workspace, tmp_path))


def test_trigger_refuses_to_start_when_a_memory_folder_exists(tmp_path):
    workspace = make_workspace(tmp_path)
    agent_memory_folder(workspace, tmp_path).mkdir(parents=True)  # the harness sets HOME=tmp_path
    completed = run_trigger(tmp_path, workspace, "true\n")
    assert not (tmp_path / "agent-record.txt").exists()
    assert completed.returncode != 0 and "RAW:" in read_or_empty(tmp_path / "deliveries.txt")


def test_trigger_disables_auto_memory_for_the_agent_only(tmp_path):
    workspace = make_workspace(tmp_path)
    run_trigger(tmp_path, workspace, 'echo "ENV:$CLAUDE_CODE_DISABLE_AUTO_MEMORY" >> "%s/agent-env.txt"\n' % tmp_path)
    assert read_or_empty(tmp_path / "agent-env.txt").strip() == "ENV:1"
    assert "CLAUDE_CODE_DISABLE_AUTO_MEMORY" not in (SCRIPTS_DIR / "cc-job-lib.sh").read_text()
