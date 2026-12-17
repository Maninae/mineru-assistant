"""Security scan S3: the review agent cannot persist anything through Claude Code's auto memory.

- The --settings turn auto memory off and deny Edit/Write (and Read) under the user's ~/.claude/.
- The trigger also sets CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 for the agent invocation only.
- There is no pre-start check on a memory folder: Claude Code keys memory by the git root when the
  workspace is a repository, so a check on agent-home's folder would never fire; the setting and the
  env var each disable memory on their own (probed).
"""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan import agent_permissions  # noqa: E402
from security_scan.agent_permissions import agent_settings, environment_problems  # noqa: E402
from security_scan_trigger_harness import make_workspace, read_or_empty, run_trigger  # noqa: E402


def test_settings_disable_auto_memory_and_deny_the_user_claude_folder(tmp_path):
    settings = agent_settings(tmp_path / "ws", "2026-01-02", tmp_path / "home")
    assert settings["autoMemoryEnabled"] is False
    deny = settings["permissions"]["deny"]
    assert "Edit(/%s/.claude/**)" % (tmp_path / "home") in deny
    assert "Read(/%s/.claude/**)" % (tmp_path / "home") in deny


def test_no_memory_folder_check_remains(tmp_path):
    assert not hasattr(agent_permissions, "agent_memory_folder")
    workspace = make_workspace(tmp_path)
    (tmp_path / ".claude" / "projects" / "anything" / "memory").mkdir(parents=True)
    assert environment_problems(workspace) == []


def test_trigger_disables_auto_memory_for_the_agent_only(tmp_path):
    workspace = make_workspace(tmp_path)
    run_trigger(tmp_path, workspace, 'echo "ENV:$CLAUDE_CODE_DISABLE_AUTO_MEMORY" >> "%s/agent-env.txt"\n' % tmp_path)
    assert read_or_empty(tmp_path / "agent-env.txt").strip() == "ENV:1"
    assert "CLAUDE_CODE_DISABLE_AUTO_MEMORY" not in (SCRIPTS_DIR / "cc-job-lib.sh").read_text()
