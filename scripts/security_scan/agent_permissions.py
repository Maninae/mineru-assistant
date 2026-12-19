"""The review agent's permission configuration (passed to Claude Code with --settings) and its preconditions.

Python 3.9 compatible (see config.py). Pure except `environment_problems` (reads two files).

The agent runs headless as the `security-scan-reviewer` agent with `--permission-mode dontAsk
--permission-prompts none`: anything not allowlisted here is denied without a prompt. Verified
with the real CLI (2.1.351) in a scratch workspace; see scripts/security_scan/CLAUDE.md.

Allowed:
  - Read: security/**, cache/security-scan/** (the intent evidence in cache/security-scan/evidence/
    included), briefs_security/**, its instruction file
  - Edit/Write (an Edit rule covers Write): today's brief, today's Telegram text,
    security/SECURITY-FAQ.md, security/indicators.json
  - Bash: only scripts/security-scan-tool.sh in its three forms (the wrapper re-validates)
No Agent and no web tools: they are not in the session's --tools and are denied as well. Threat
research is a separate, web-only trigger step (research_step.py) whose output the reviewer reads.
Hooks are disabled.
Auto memory is off (`autoMemoryEnabled: false`, plus CLAUDE_CODE_DISABLE_AUTO_MEMORY=1 from the
trigger) and the user's ~/.claude/ is denied: Claude Code otherwise auto-allows writes to the
memory folder even in dontAsk mode, which would let one run leave instructions for the next. Each
of the setting and the env var disables memory on its own (probed with CLI 2.1.351).
Absolute paths use the `//` prefix (Claude Code permission syntax).
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from security_scan.removable_volumes import resolved_real_path
from security_scan.engine_env_check import ENGINE_RENDERED_ENV_KEYS, engine_env_problems  # noqa: F401

REVIEWER_AGENT = "security-scan-reviewer"
SESSION_TOOLS = "Read,Edit,Write,Bash"
# Not in the session's tools at all; denied as well in case a future CLI adds them back implicitly.
DENIED_TOOLS = ("Agent", "WebSearch", "WebFetch")
FORBIDDEN_PROJECT_SETTINGS_KEYS = ("permissions", "hooks", "apiKeyHelper", "statusLine", "enabledPlugins", "mcpServers")
# `env` is allowed only as the installer's own block (engine_env_check.py); anything else in it refuses.
ENV_SETTINGS_KEY = "env"
WRAPPER_RELATIVE_PATH = "scripts/security-scan-tool.sh"
AGENT_HOME_RELATIVE_PATH = "cache/security-scan/agent-home"
INSTRUCTION_FILE_NAMES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude/CLAUDE.md", ".claude/AGENTS.md",
                          ".claude/rules/**")
INSTRUCTION_FILE_GLOBS = ("**/CLAUDE.md", "**/CLAUDE.local.md", "**/AGENTS.md", "**/.claude/rules/**")
# Only settings.json: the agent runs with --setting-sources project, which skips settings.local.json
# (probed with CLI 2.1.351: a git-root settings.local.json's permissions, env, and hooks did not apply,
# and its env did apply once `local` was added). settings.local.json stays in the trigger's fingerprint.
PROJECT_SETTINGS_FILE_NAMES = ("settings.json",)


def agent_home_path(mineru_home: Path) -> Path:
    """The empty folder the agent runs from (its primary working directory)."""
    return mineru_home / AGENT_HOME_RELATIVE_PATH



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


# Workspace-relative locations the agent may read (folders get `/**`), write, and must never write.
READ_FOLDERS = ("security", "cache/security-scan", "briefs_security")
READ_FILES = ("recurring/security-scan.md",)
EDIT_FILES = ("security/SECURITY-FAQ.md", "security/indicators.json")
DENIED_EDIT_FILES = ("security/baseline.json", "security/approvals.log")
# The intent evidence is written only by the trigger's mechanical step; denying it is a second layer
# behind the allowlist (which never allowed it) and the trigger's fingerprint (which covers it).
DENIED_EDIT_FOLDERS = ("scripts", ".claude", "cache/security-scan/evidence")
# Linked from the engine checkout in a real install; their resolved folders are denied too.
ENGINE_LINKED_PATHS = ("scripts/security_scan", WRAPPER_RELATIVE_PATH, "scripts/trigger-security-scan-claude-code.sh",
                       "scripts/cc-job-lib.sh", ".claude/agents/%s.md" % REVIEWER_AGENT)
ENGINE_DENIED_FOLDERS = ("scripts", "engine")


def path_forms(path: Path) -> List[str]:
    """The path as written and, when different, its fully resolved form (links and `..`, component-wise).

    Claude Code checks a rule against the path the tool was given and against the resolved path,
    so in a real install (security/ and briefs_security/ are links into profiles/<name>/) a rule
    naming only the link path never matches. A path that resolves onto a removable volume keeps
    only its written form; environment_problems refuses to start the agent in that case.
    """
    forms = [str(path)]
    resolved = resolved_real_path(path)
    if resolved is not None and resolved not in forms:
        forms.append(resolved)
    return forms


def engine_root_of(mineru_home: Path) -> Optional[Path]:
    """The engine checkout that `scripts/security_scan` resolves into (the workspace itself when copied)."""
    resolved = resolved_real_path(mineru_home / "scripts" / "security_scan")
    return Path(resolved).parent.parent if resolved is not None else None


def rule_targets(mineru_home: Path, today: str) -> Dict[str, List[str]]:
    """Every path a rule names, grouped by rule kind, each in all its forms (`//`-prefixed globs included)."""
    def files(relatives):
        return [form for relative in relatives for form in path_forms(mineru_home / relative)]

    def folders(relatives):
        return ["%s/**" % form for relative in relatives for form in path_forms(mineru_home / relative)]

    edits = files(("briefs_security/security-scan-%s.md" % today,
                   "cache/security-scan/telegram/security-scan-telegram-%s.md" % today) + EDIT_FILES)
    denied = files(DENIED_EDIT_FILES) + folders(DENIED_EDIT_FOLDERS)
    engine_root = engine_root_of(mineru_home)
    for relative in ENGINE_LINKED_PATHS:
        resolved = resolved_real_path(mineru_home / relative)
        if resolved is not None:
            resolved_path = Path(resolved)
            denied.append("%s/**" % (resolved_path if relative == "scripts/security_scan" else resolved_path.parent))
    if engine_root is not None:
        denied += ["%s/**" % (engine_root / name) for name in ENGINE_DENIED_FOLDERS]
    return {"read": folders(READ_FOLDERS) + files(READ_FILES), "edit": edits,
            "deny_edit": list(dict.fromkeys(denied))}


def agent_settings(mineru_home: Path, today: str, user_home: Path) -> Dict[str, Any]:
    """The --settings JSON for today's agent run (every Read/Edit rule in link and resolved form)."""
    user_claude = absolute_rule_path(user_home / ".claude")
    wrapper = str(mineru_home / WRAPPER_RELATIVE_PATH)
    targets = rule_targets(mineru_home, today)
    allow = ["Read(/%s)" % path for path in targets["read"]] + ["Edit(/%s)" % path for path in targets["edit"]]
    # The wrapper finds its workspace from the path it was invoked by: only the workspace form is allowed.
    allow += [
        "Bash(%s pending)" % wrapper,
        "Bash(%s inspect *)" % wrapper,
        "Bash(%s check-indicators)" % wrapper,
        "Bash(%s check-indicators *)" % wrapper,
    ]
    deny = list(DENIED_TOOLS) + ["Edit(/%s)" % path for path in targets["deny_edit"]] + [
        "Edit(%s/**)" % user_claude,
        "Read(%s/**)" % user_claude,
    ]
    return {"permissions": {"defaultMode": "dontAsk", "allow": allow, "deny": deny}, "disableAllHooks": True,
            "autoMemoryEnabled": False, "claudeMdExcludes": instruction_file_excludes(agent_home_path(mineru_home), user_home)}


def layout_problems(mineru_home: Path) -> List[str]:
    """Allowed locations whose links resolve onto a removable volume or outside the workspace and engine roots."""
    roots = [Path(resolved_real_path(mineru_home) or str(mineru_home))]
    engine_root = engine_root_of(mineru_home)
    if engine_root is not None:
        roots.append(engine_root)
    problems = []  # type: List[str]
    for relative in READ_FOLDERS + READ_FILES + EDIT_FILES + ("briefs_security", "cache/security-scan/telegram"):
        resolved = resolved_real_path(mineru_home / relative)
        if resolved is None:
            problems.append("%s resolves onto a removable volume" % relative)
        elif not any(resolved == str(root) or resolved.startswith(str(root) + "/") for root in roots):
            problems.append("%s resolves outside the workspace and engine roots (%s)" % (relative, resolved))
    return problems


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


def settings_file_problem(settings_path: Path, mineru_home: Path) -> str:
    """Why a project settings file would widen the agent's permissions or environment ("" when it would not)."""
    if not settings_path.exists():
        return ""
    try:
        document = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "%s is unreadable" % settings_path
    if not isinstance(document, dict):
        return "%s is not a JSON object" % settings_path
    reasons = ["sets %s" % key for key in FORBIDDEN_PROJECT_SETTINGS_KEYS if key in document]
    if ENV_SETTINGS_KEY in document:
        reasons.extend(engine_env_problems(document[ENV_SETTINGS_KEY], mineru_home))
    if reasons:
        return "%s: %s; this would apply to the restricted agent" % (settings_path, "; ".join(reasons))
    return ""


def environment_problems(mineru_home: Path) -> List[str]:
    """Reasons not to start the agent.

    - agent-home is not empty (anything there is readable without a rule, and a CLAUDE.md or
      .claude/ there would configure the agent);
    - a project settings.json (workspace, agent-home, git root) sets a key that could widen
      permissions or change the agent's environment;
    - an agent definition or the wrapper is missing.
    """
    problems = layout_problems(mineru_home)
    agent_home = agent_home_path(mineru_home)
    if agent_home.is_dir() and any(agent_home.iterdir()):
        problems.append("cache/security-scan/agent-home is not empty; the trigger keeps it empty")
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
            problem = settings_file_problem(settings_path, mineru_home)
            if problem:
                problems.append(problem)
    if not (mineru_home / ".claude" / "agents" / (REVIEWER_AGENT + ".md")).is_file():
        problems.append("agent definition .claude/agents/%s.md is missing" % REVIEWER_AGENT)
    if not (mineru_home / WRAPPER_RELATIVE_PATH).is_file():
        problems.append("%s is missing" % WRAPPER_RELATIVE_PATH)
    return problems
