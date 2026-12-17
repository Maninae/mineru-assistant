"""Collector: AI-agent configuration that can run code (the main target of current attacks).

Python 3.9 compatible (see config.py).

Sources -> items (a new or changed hook, status line, folder-open task, Cursor rule,
MCP server, or plugin marketplace is `high`; skills/commands/agents/plugins are `review`):
  - hooks + statusLine + env key names in ~/.claude/settings*.json, the workspace's
    `.claude/settings*.json`, and every repo-level `.claude/` / `.gemini/` settings file
  - hooks shipped inside installed plugins (`<installPath>/hooks/hooks.json`)
  - MCP servers in ~/.claude.json (user and per-project) and every `.mcp.json`
  - skills, commands, custom agents (content hashes), user CLAUDE.md, installed
    plugins and marketplaces
  - repo files: `.cursor/rules/*`, `.vscode/tasks.json` folderOpen tasks, `.github/setup.js`
    (over 1 MB is a rule violation: the AI Hulud loader is ~7 MB)
Parsing lives in agent_config_parsing; tree hashing in agent_tree_hashing.
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Set

from security_scan import agent_config_parsing as parsing
from security_scan.agent_tree_hashing import hash_directory_tree
from security_scan.bounded_io import display_path, read_text_in_process, sha256_of_file
from security_scan.config import LARGE_SETUP_JS_BYTES
from security_scan.machine_context import MachineContext
from security_scan.removable_volumes import lands_on_removable_volume, safe_is_dir, safe_is_file
from security_scan.model import CollectorResult, make_item, make_violation
from security_scan.referenced_scripts import add_script_items, local_files_in_command


def load_json_file(path: Path, result: CollectorResult, source: str) -> Any:
    """Parsed JSON, or None with an error recorded (and the source marked failed)."""
    try:
        return json.loads(read_text_in_process(path, max_bytes=8 * 1024 * 1024))
    except (OSError, ValueError) as load_error:
        result.errors.append("cannot parse %s: %s" % (display_path(path), type(load_error).__name__))
        result.failed_sources.append(source)
        return None


def add_settings_items(path: Path, settings: Any, result: CollectorResult, source: str) -> None:
    """Hooks, status line, env key names of one settings file, and the local scripts its hooks run.

    Relative hook paths resolve against the folder holding `.claude/` (or `hooks/` for a plugin).
    """
    where = display_path(path)
    project_dir = path.parent.parent
    for hook in parsing.extract_hooks(settings):
        add_script_items(local_files_in_command(hook["command"], project_dir), "hook-scripts", True, result)
        result.items.append(make_item(
            "hook|%s|%s|%s|%s" % (where, hook["event"], hook["matcher"], parsing.command_digest(hook["command"])),
            source, facts=parsing.stored_command(hook["command"]),
            info={"file": where, "event": hook["event"]}, alert_high=True))
    status_command = parsing.extract_status_line_command(settings)
    if status_command:
        add_script_items(local_files_in_command(status_command, project_dir), "hook-scripts", True, result)
        result.items.append(make_item(
            "statusline|%s" % where, source, facts=parsing.stored_command(status_command), alert_high=True))
    keys = parsing.env_key_names(settings)
    if keys:
        result.items.append(make_item("settings-env|%s" % where, source, facts={"env_keys": keys}))


def collect_settings_files(context: MachineContext, result: CollectorResult) -> None:
    """User, workspace, and repo-level Claude/Gemini settings files (deduplicated by real path)."""
    candidates = [context.home / ".claude" / "settings.json", context.home / ".claude" / "settings.local.json"]
    candidates += sorted((context.mineru_home / ".claude").glob("settings*.json")) if safe_is_dir((context.mineru_home / ".claude")) else []
    tree = context.project_tree
    if tree is not None:
        candidates += tree.claude_settings_files + tree.gemini_settings_files
    seen = set()  # type: Set[str]
    for path in candidates:
        real = str(path.resolve()) if not lands_on_removable_volume(path) and path.exists() else ""
        if not real or real in seen:
            continue
        seen.add(real)
        source = "settings:%s" % display_path(path)
        settings = load_json_file(path, result, source)
        if settings is not None:
            add_settings_items(path, settings, result, source)


def collect_mcp_servers(context: MachineContext, result: CollectorResult) -> None:
    """MCP servers from ~/.claude.json (user + per-project) and every `.mcp.json`."""
    claude_json = context.home / ".claude.json"
    if safe_is_file(claude_json):
        document = load_json_file(claude_json, result, "claude.json")
        if isinstance(document, dict):
            for name, server in sorted((document.get("mcpServers") or {}).items()):
                result.items.append(make_item("mcp|user|%s" % name, "claude.json",
                                              facts=parsing.summarize_mcp_server(server), alert_high=True))
            for project_path, project in sorted((document.get("projects") or {}).items()):
                servers = project.get("mcpServers") if isinstance(project, dict) else None
                for name, server in sorted((servers or {}).items()):
                    result.items.append(make_item(
                        "mcp|project:%s|%s" % (display_path(Path(project_path)), name), "claude.json",
                        facts=parsing.summarize_mcp_server(server), alert_high=True))
    for path in (context.project_tree.mcp_json_files if context.project_tree else []):
        source = "mcp-json:%s" % display_path(path)
        document = load_json_file(path, result, source)
        servers = document.get("mcpServers") if isinstance(document, dict) else None
        for name, server in sorted((servers or {}).items()):
            result.items.append(make_item("mcp|%s|%s" % (display_path(path), name), source,
                                          facts=parsing.summarize_mcp_server(server), alert_high=True))


def collect_user_extensions(context: MachineContext, result: CollectorResult) -> None:
    """Skills (tree hash), commands and agents (file hash), user CLAUDE.md, plugins, marketplaces."""
    claude_home = context.home / ".claude"
    skills_directory = claude_home / "skills"
    if safe_is_dir(skills_directory):
        for skill_path in sorted(skills_directory.iterdir()):
            if skill_path.name.startswith("."):
                continue
            digest, file_count = hash_directory_tree(skill_path)
            result.items.append(make_item("skill|%s" % skill_path.name, "skills",
                                          facts={"tree_sha256": digest}, info={"files": file_count}))
    for kind in ("commands", "agents"):
        directory = claude_home / kind
        for path in sorted(directory.glob("*.md")) if safe_is_dir(directory) else []:
            result.items.append(make_item("%s|%s" % (kind[:-1], path.name), kind, facts={"sha256": sha256_of_file(path)}))
    user_instructions = claude_home / "CLAUDE.md"
    if safe_is_file(user_instructions):
        result.items.append(make_item("claude-md|user", "claude-md", facts={"sha256": sha256_of_file(user_instructions)}))
    collect_plugins(claude_home / "plugins", result)


def collect_plugins(plugins_directory: Path, result: CollectorResult) -> None:
    """Installed plugins (version + commit), their bundled hooks, and known marketplaces."""
    installed = plugins_directory / "installed_plugins.json"
    if safe_is_file(installed):
        document = load_json_file(installed, result, "plugins")
        plugins = document.get("plugins", document) if isinstance(document, dict) else {}
        for plugin_id, installs in sorted(plugins.items()):
            for install in installs if isinstance(installs, list) else []:
                if not isinstance(install, dict):
                    continue
                result.items.append(make_item(
                    "plugin|%s|%s" % (plugin_id, install.get("scope", "")), "plugins",
                    facts={"version": str(install.get("version", "")), "commit": str(install.get("gitCommitSha", ""))}))
                hooks_file = Path(str(install.get("installPath", ""))) / "hooks" / "hooks.json"
                if install.get("installPath") and safe_is_file(hooks_file):
                    hooks_document = load_json_file(hooks_file, result, "plugins")
                    if hooks_document is not None:
                        add_settings_items(hooks_file, hooks_document, result, "plugins")
    marketplaces = plugins_directory / "known_marketplaces.json"
    if safe_is_file(marketplaces):
        document = load_json_file(marketplaces, result, "plugins")
        for name, entry in sorted((document or {}).items()) if isinstance(document, dict) else []:
            source = entry.get("source") if isinstance(entry, dict) else None
            result.items.append(make_item("marketplace|%s" % name, "plugins",
                                          facts={"source": source if isinstance(source, dict) else str(source)}, alert_high=True))


def collect_repo_files(context: MachineContext, result: CollectorResult) -> None:
    """Cursor rules, VS Code folder-open tasks, `.github/setup.js` across the project roots."""
    tree = context.project_tree
    if tree is None:
        return
    for path in tree.cursor_rule_files:
        result.items.append(make_item("cursor-rule|%s" % display_path(path), "repo-files",
                                      facts={"sha256": sha256_of_file(path)}, alert_high=True))
    for path in tree.vscode_task_files:
        try:
            document = parsing.parse_jsonc(read_text_in_process(path))
        except (OSError, ValueError) as parse_error:
            result.errors.append("cannot parse %s: %s" % (display_path(path), type(parse_error).__name__))
            continue
        for task in parsing.folder_open_tasks(document):
            result.items.append(make_item(
                "vscode-folder-open|%s|%s" % (display_path(path), task["label"]), "repo-files",
                facts=parsing.stored_command(task["command"]), alert_high=True))
    for path in tree.github_setup_js_files:
        size = path.stat().st_size
        result.items.append(make_item("github-setup-js|%s" % display_path(path), "repo-files",
                                      facts={"sha256": sha256_of_file(path)}, info={"bytes": size}, alert_high=True))
        if size > LARGE_SETUP_JS_BYTES:
            result.violations.append(make_violation(
                "large_github_setup_js", display_path(path),
                "%s is %d bytes: large `.github/setup.js` files are the AI Hulud loader's shape" % (display_path(path), size),
                {"bytes": size}))


def collect(context: MachineContext) -> CollectorResult:
    """All agent-configuration sources; an unreadable file is an error, never a crash."""
    result = CollectorResult()
    if context.project_tree is None:
        result.errors.append("project walk unavailable; repo-level agent files not checked")
        result.complete = False
    for step in (collect_settings_files, collect_mcp_servers, collect_user_extensions, collect_repo_files):
        try:
            step(context, result)
        except OSError as step_error:
            result.errors.append("%s: %s" % (step.__name__, step_error))
            result.complete = False
    deduplicated = {}  # type: Dict[str, dict]
    for item in result.items:
        deduplicated.setdefault(item["id"], item)
    result.items = list(deduplicated.values())
    return result
