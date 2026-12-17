"""Pure parsers for AI-agent configuration: hooks, status lines, MCP servers, VS Code tasks.

Python 3.9 compatible (see config.py). No I/O here: callers pass parsed JSON in.

Why these matter: a coding agent runs hook commands, its status-line command, and
MCP server commands on its own, and VS Code runs `folderOpen` tasks on open. The
current repo-poisoning worm (AI Hulud) plants exactly these, so every one is
inventoried with its full command text (bounded) for the reviewer to read.

Secrets: MCP `env` values, headers, and URL query strings can hold tokens, so only
env KEY NAMES, the URL without its query, and a hash of the arguments are kept.
"""

import hashlib
import json
import re
from typing import Any, Dict, List
from urllib.parse import urlsplit

from security_scan.config import MAX_STORED_COMMAND_CHARS

RUNTIME_FETCHERS = ("npx", "uvx", "bunx", "pnpx", "pipx", "dlx")
JSONC_LINE_COMMENT = re.compile(r"^\s*//.*$", re.MULTILINE)
JSONC_TRAILING_COMMA = re.compile(r",(\s*[}\]])")
FOLDER_OPEN_RUN_ON = "folderOpen"


def bounded_command(text: str) -> str:
    """Command text cut to the stored maximum (the hash keeps full identity)."""
    return text if len(text) <= MAX_STORED_COMMAND_CHARS else text[:MAX_STORED_COMMAND_CHARS] + "..."


def command_digest(text: str) -> str:
    """12-hex digest of a full command, used in item identity."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def extract_hooks(settings: Dict[str, Any]) -> List[Dict[str, str]]:
    """Every hook command in a Claude/Gemini-style settings dict.

    Shape handled: {"hooks": {"<Event>": [{"matcher": "...", "hooks": [{"type": "command",
    "command": "..."}]}]}}; a bare list of {"command": ...} under the event is accepted too.
    Returns:
        [{"event", "matcher", "command"}] in file order.
    """
    found = []  # type: List[Dict[str, str]]
    hooks = settings.get("hooks") if isinstance(settings, dict) else None
    if not isinstance(hooks, dict):
        return found
    for event, groups in hooks.items():
        for group in groups if isinstance(groups, list) else []:
            if not isinstance(group, dict):
                continue
            matcher = str(group.get("matcher", ""))
            inner = group.get("hooks")
            entries = inner if isinstance(inner, list) else [group]
            for entry in entries:
                if isinstance(entry, dict) and entry.get("command"):
                    found.append({"event": str(event), "matcher": matcher, "command": str(entry["command"])})
    return found


def extract_status_line_command(settings: Dict[str, Any]) -> str:
    """The `statusLine.command` an agent runs on every render, or ""."""
    status_line = settings.get("statusLine") if isinstance(settings, dict) else None
    if isinstance(status_line, dict) and status_line.get("command"):
        return str(status_line["command"])
    return ""


def env_key_names(settings: Dict[str, Any]) -> List[str]:
    """Names (never values) of env vars a settings file injects into every agent session."""
    environment = settings.get("env") if isinstance(settings, dict) else None
    return sorted(str(key) for key in environment) if isinstance(environment, dict) else []


def summarize_mcp_server(server: Dict[str, Any]) -> Dict[str, Any]:
    """Comparable, secret-free summary of one MCP server entry.

    - stdio servers: command, argument hash, first package-like argument, runtime fetch flag.
    - http/sse servers: scheme://host/path without the query string.
    """
    if not isinstance(server, dict):
        return {"malformed": True}
    if server.get("url"):
        parts = urlsplit(str(server["url"]))
        return {"transport": str(server.get("type", "http")), "url": "%s://%s%s" % (parts.scheme, parts.netloc, parts.path)}
    command = str(server.get("command", ""))
    arguments = [str(argument) for argument in server.get("args", []) or []]
    command_name = command.rsplit("/", 1)[-1]
    package = next((argument for argument in arguments if not argument.startswith("-")), "")
    return {
        "transport": str(server.get("type", "stdio")),
        "command": bounded_command(command),
        "package_or_script": bounded_command(package),
        "args_sha256": command_digest(json.dumps(arguments)),
        "fetches_code_at_runtime": command_name in RUNTIME_FETCHERS or any(
            argument in RUNTIME_FETCHERS or argument == "dlx" for argument in arguments[:2]),
        "env_keys": sorted(str(key) for key in (server.get("env") or {})) if isinstance(server.get("env"), dict) else [],
    }


def parse_jsonc(text: str) -> Any:
    """json.loads that tolerates the `//` line comments and trailing commas VS Code files use."""
    without_comments = JSONC_LINE_COMMENT.sub("", text)
    return json.loads(JSONC_TRAILING_COMMA.sub(r"\1", without_comments))


def folder_open_tasks(tasks_document: Any) -> List[Dict[str, str]]:
    """VS Code tasks that run automatically when the folder is opened."""
    found = []  # type: List[Dict[str, str]]
    tasks = tasks_document.get("tasks") if isinstance(tasks_document, dict) else None
    for task in tasks if isinstance(tasks, list) else []:
        if not isinstance(task, dict):
            continue
        run_options = task.get("runOptions")
        if isinstance(run_options, dict) and run_options.get("runOn") == FOLDER_OPEN_RUN_ON:
            command = " ".join([str(task.get("command", ""))] + [str(argument) for argument in task.get("args", []) or []])
            found.append({"label": str(task.get("label", "")), "command": command.strip()})
    return found
