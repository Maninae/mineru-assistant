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
No Agent and no web tools: they are not in the session's --tools and are denied as well. Threat
research is a separate, web-only trigger step (research_step.py) whose output the reviewer reads.
Hooks are disabled.
Auto memory is off (`autoMemoryEnabled: false`, plus CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 from the
trigger) and the user's ~/.claude/ is denied: Claude Code otherwise auto-allows writes to the
memory folder even in dontAsk mode, which would let one run leave instructions for the next.
Absolute paths use the `//` prefix (Claude Code permission syntax).
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

REVIEWER_AGENT = "security-scan-reviewer"
SESSION_TOOLS = "Read,Edit,Write,Bash"
# Not in the session's tools at all; denied as well in case a future CLI adds them back implicitly.
DENIED_TOOLS = ("Agent", "WebSearch", "WebFetch")
FORBIDDEN_PROJECT_SETTINGS_KEYS = ("permissions", "hooks", "env", "apiKeyHelper", "statusLine", "enabledPlugins",
                                  "mcpServers")
WRAPPER_RELATIVE_PATH = "scripts/security-scan-tool.sh"
AGENT_HOME_RELATIVE_PATH = "cache/security-scan/agent-home"
INSTRUCTION_FILE_NAMES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude/CLAUDE.md", ".claude/AGENTS.md",
                          ".claude/rules/**")
INSTRUCTION_FILE_GLOBS = ("**/CLAUDE.md", "**/CLAUDE.local.md", "**/AGENTS.md", "**/.claude/rules/**")
# Only settings.json: the agent runs with --setting-sources project, which skips settings.local.json
# (probed with CLI 2.1.351: a git-root settings.local.json's permissions, env, and hooks did not apply,
# and its env did apply once `local` was added). settings.local.json stays in the trigger's fingerprint.
PROJECT_SETTINGS_FILE_NAMES = ("settings.json",)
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


def instruction_file_excludes(start_folder: Path, user_home: Path) -> List[str]:
    """claudeMdExcludes: every instruction file Claude Code would load for a session started in `start_folder`.

    It loads CLAUDE.md / CLAUDE.local.md / .claude/CLAUDE.md / .claude/rules / AGENTS.md from the
    starting folder upward, plus ~/.claude/CLAUDE.md and ~/.claude/rules. The agent's only
    instructions are its definition and the job file, so all of them are excluded: exact absolute
    paths for each level (literal and resolved), then catch-all globs.
    """
    folders = []  # type: List[Path]
    for start in (start_folder, start_folder.resolve()):
        for folder in [start] + list(start.parents)[:-1]:
            if folder not in folders:
                folders.append(folder)
    excludes = ["%s/%s" % (folder, name) for folder in folders for name in INSTRUCTION_FILE_NAMES]
    excludes += ["%s/.claude/CLAUDE.md" % user_home, "%s/.claude/rules/**" % user_home]
    return excludes + list(INSTRUCTION_FILE_GLOBS)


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
    ]  # type: List[str]
    deny = list(DENIED_TOOLS) + [
        "Edit(%s/security/baseline.json)" % home,
        "Edit(%s/security/approvals.log)" % home,
        "Edit(%s/scripts/**)" % home,
        "Edit(%s/.claude/**)" % home,
        "Edit(%s/**)" % user_claude,
        "Read(%s/**)" % user_claude,
    ]
    return {"permissions": {"defaultMode": "dontAsk", "allow": allow, "deny": deny}, "disableAllHooks": True,
            "autoMemoryEnabled": False, "claudeMdExcludes": instruction_file_excludes(agent_home_path(mineru_home), user_home)}


def agent_cli_arguments(settings_path: Path) -> List[str]:
    """CLI arguments that replace `--permission-mode bypassPermissions` (one per line in the args file)."""
    return ["--agent", REVIEWER_AGENT, "--setting-sources", "project", "--tools", SESSION_TOOLS,
            "--permission-mode", "dontAsk", "--permission-prompts", "none", "--settings", str(settings_path),
            "--strict-mcp-config", "--no-session-persistence"]


def enclosing_git_root(folder: Path) -> Optional[Path]:
    """The nearest folder at or above `folder` holding `.git` (Claude Code keeps settings.local.json there)."""
    for candidate in [folder] + list(folder.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def settings_file_problem(settings_path: Path) -> str:
    """Why a project settings file would widen the agent's permissions ("" when it would not)."""
    if not settings_path.exists():
        return ""
    try:
        document = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "%s is unreadable" % settings_path
    present = [key for key in FORBIDDEN_PROJECT_SETTINGS_KEYS if isinstance(document, dict) and key in document]
    if present:
        return "%s sets %s, which would apply to the restricted agent" % (settings_path, ", ".join(present))
    return ""


def environment_problems(mineru_home: Path, user_home: Path) -> List[str]:
    """Reasons not to start the agent.

    - agent-home is not empty (anything there is readable without a rule, and a CLAUDE.md or
      .claude/ there would configure the agent);
    - a project settings.json (workspace, agent-home, git root) sets a key that could widen
      permissions or change the agent's environment;
    - an auto-memory folder exists for the agent's working folder;
    - an agent definition or the wrapper is missing.
    """
    problems = []  # type: List[str]
    agent_home = agent_home_path(mineru_home)
    if agent_home.is_dir() and any(agent_home.iterdir()):
        problems.append("cache/security-scan/agent-home is not empty; the trigger keeps it empty")
    for workspace in sorted({mineru_home, mineru_home.resolve()}):
        memory = agent_memory_folder(workspace, user_home)
        if memory.exists() or memory.is_symlink():
            problems.append("an auto-memory folder exists for the agent's working folder: %s" % memory)
    settings_folders = [mineru_home / ".claude", agent_home / ".claude"]
    git_root = enclosing_git_root(agent_home)
    if git_root is not None:
        settings_folders.append(git_root / ".claude")
    checked = set()
    for folder in settings_folders:
        for name in PROJECT_SETTINGS_FILE_NAMES:
            settings_path = folder / name
            if settings_path in checked:
                continue
            checked.add(settings_path)
            problem = settings_file_problem(settings_path)
            if problem:
                problems.append(problem)
    if not (mineru_home / ".claude" / "agents" / (REVIEWER_AGENT + ".md")).is_file():
        problems.append("agent definition .claude/agents/%s.md is missing" % REVIEWER_AGENT)
    if not (mineru_home / WRAPPER_RELATIVE_PATH).is_file():
        problems.append("%s is missing" % WRAPPER_RELATIVE_PATH)
    return problems
