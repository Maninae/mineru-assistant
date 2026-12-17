"""The review agent's permission configuration (passed to Claude Code with --settings) and its preconditions.

Python 3.9 compatible (see config.py). Pure except `environment_problems` (reads two files).

The agent runs headless as the `security-scan-reviewer` agent with `--permission-mode dontAsk
--permission-prompts none`: anything not allowlisted here is denied without a prompt. Verified
with the real CLI (2.1.351) in a scratch workspace; see scripts/security_scan/CLAUDE.md.

Allowed:
  - Read: security/**, cache/security-scan/**, briefs_security/**, its instruction file
  - Edit/Write (an Edit rule covers Write): today's brief, today's Telegram text,
    security/SECURITY-FAQ.md, security/indicators.json
  - Bash: only scripts/security-scan-tool.sh in its three forms (the wrapper re-validates)
  - Agent: only security-threat-researcher (whose own tools are WebSearch + WebFetch)
  - WebSearch/WebFetch: present in the session for the researcher; the reviewer's own
    tool list (its agent definition) does not include them
Hooks are disabled and the built-in agent types are denied explicitly.
Auto memory is off (`autoMemoryEnabled: false`, plus CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 from the
trigger) and the user's ~/.claude/ is denied: Claude Code otherwise auto-allows writes to the
memory folder even in dontAsk mode, which would let one run leave instructions for the next.
Absolute paths use the `//` prefix (Claude Code permission syntax).
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List

REVIEWER_AGENT = "security-scan-reviewer"
RESEARCHER_AGENT = "security-threat-researcher"
SESSION_TOOLS = "Read,Edit,Write,Bash,Agent,WebSearch,WebFetch"
DENIED_AGENT_TYPES = ("general-purpose", "Explore", "Plan", "statusline-setup", "claude", "web-fetch", REVIEWER_AGENT)
FORBIDDEN_PROJECT_SETTINGS_KEYS = ("permissions", "hooks", "apiKeyHelper", "statusLine", "enabledPlugins", "mcpServers")
WRAPPER_RELATIVE_PATH = "scripts/security-scan-tool.sh"
AGENT_HOME_RELATIVE_PATH = "cache/security-scan/agent-home"
# Claude Code names a project's folder under ~/.claude/projects/ by replacing these characters with '-'.
PROJECT_SLUG_REPLACED = re.compile(r"[^A-Za-z0-9]")


def agent_home_path(mineru_home: Path) -> Path:
    """The empty folder the agent runs from (its primary working directory)."""
    return mineru_home / AGENT_HOME_RELATIVE_PATH


def agent_memory_folder(mineru_home: Path, user_home: Path) -> Path:
    """Where Claude Code would keep auto memory for a session started in the agent's folder."""
    slug = PROJECT_SLUG_REPLACED.sub("-", str(agent_home_path(mineru_home)))
    return user_home / ".claude" / "projects" / slug / "memory"


def absolute_rule_path(path: Path) -> str:
    """`//abs/path` form of an absolute path for a permission rule."""
    return "/" + str(path)


def agent_settings(mineru_home: Path, today: str, user_home: Path) -> Dict[str, Any]:
    """The --settings JSON for today's agent run."""
    home = absolute_rule_path(mineru_home)
    user_claude = absolute_rule_path(user_home / ".claude")
    wrapper = str(mineru_home / WRAPPER_RELATIVE_PATH)
    allow = [
        "Read(%s/security/**)" % home,
        "Read(%s/cache/security-scan/**)" % home,
        "Read(%s/briefs_security/**)" % home,
        "Read(%s/recurring/security-scan.md)" % home,
        "Edit(%s/briefs_security/security-scan-%s.md)" % (home, today),
        "Edit(%s/cache/security-scan/telegram/security-scan-telegram-%s.md)" % (home, today),
        "Edit(%s/security/SECURITY-FAQ.md)" % home,
        "Edit(%s/security/indicators.json)" % home,
        "Bash(%s pending)" % wrapper,
        "Bash(%s inspect *)" % wrapper,
        "Bash(%s check-indicators)" % wrapper,
        "Bash(%s check-indicators *)" % wrapper,
        "Agent(%s)" % RESEARCHER_AGENT,
        "WebSearch",
        "WebFetch",
    ]  # type: List[str]
    deny = ["Agent(%s)" % name for name in DENIED_AGENT_TYPES] + [
        "Edit(%s/security/baseline.json)" % home,
        "Edit(%s/security/approvals.log)" % home,
        "Edit(%s/scripts/**)" % home,
        "Edit(%s/.claude/**)" % home,
        "Edit(%s/**)" % user_claude,
        "Read(%s/**)" % user_claude,
    ]
    return {"permissions": {"defaultMode": "dontAsk", "allow": allow, "deny": deny}, "disableAllHooks": True,
            "autoMemoryEnabled": False}


def agent_cli_arguments(settings_path: Path) -> List[str]:
    """CLI arguments that replace `--permission-mode bypassPermissions` (one per line in the args file)."""
    return ["--agent", REVIEWER_AGENT, "--setting-sources", "project", "--tools", SESSION_TOOLS,
            "--permission-mode", "dontAsk", "--permission-prompts", "none", "--settings", str(settings_path),
            "--strict-mcp-config", "--no-session-persistence"]


def environment_problems(mineru_home: Path, user_home: Path) -> List[str]:
    """Reasons not to start the agent: project settings that could widen permissions, missing definitions,
    or an auto-memory folder for its working folder (something a run could have left for the next)."""
    problems = []  # type: List[str]
    for workspace in sorted({mineru_home, mineru_home.resolve()}):
        memory = agent_memory_folder(workspace, user_home)
        if memory.exists() or memory.is_symlink():
            problems.append("an auto-memory folder exists for the agent's working folder: %s" % memory)
    project_settings = mineru_home / ".claude" / "settings.json"
    if project_settings.exists():
        try:
            document = json.loads(project_settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            problems.append(".claude/settings.json is unreadable")
            document = {}
        present = [key for key in FORBIDDEN_PROJECT_SETTINGS_KEYS if isinstance(document, dict) and key in document]
        if present:
            problems.append(".claude/settings.json sets %s, which would apply to the restricted agent" % ", ".join(present))
    for name in (REVIEWER_AGENT, RESEARCHER_AGENT):
        if not (mineru_home / ".claude" / "agents" / (name + ".md")).is_file():
            problems.append("agent definition .claude/agents/%s.md is missing" % name)
    if not (mineru_home / WRAPPER_RELATIVE_PATH).is_file():
        problems.append("%s is missing" % WRAPPER_RELATIVE_PATH)
    return problems
