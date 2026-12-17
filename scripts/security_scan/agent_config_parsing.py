"""Pure parsers for AI-agent configuration: hooks, status lines, MCP servers, VS Code tasks.

Python 3.9 compatible (see config.py). No I/O here: callers pass parsed JSON in.

Why these matter: a coding agent runs hook commands, its status-line command, and
MCP server commands on its own, and VS Code runs `folderOpen` tasks on open. The
current repo-poisoning worm (AI Hulud) plants exactly these, so every one is
inventoried with its full command text (bounded) for the reviewer to read.

Secrets: every stored command goes through redaction.redact_text (the readable copy)
plus a digest of the original (the compared copy). MCP servers keep only the launcher
basename, the runtime-fetch flag, the package/script name when unambiguous, env KEY
NAMES, the redacted URL, and an argument digest.
"""

import hashlib
import json
import re
from typing import Any, Dict, List

from security_scan.config import MAX_STORED_COMMAND_CHARS
from security_scan.redaction import redact_text, redact_url, looks_like_token, value_digest

RUNTIME_FETCHERS = ("npx", "uvx", "bunx", "pnpx", "pipx", "dlx")
# Launcher flags known to take no value; any other flag is assumed to consume the next argument.
VALUELESS_LAUNCHER_FLAGS = frozenset({"-y", "--yes", "-q", "--quiet", "--silent", "--no-install", "--prefer-offline", "-p"})
PACKAGE_SPEC = re.compile(r"^(@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*(@[\w.^~<>=*-]+)?$")
LOCAL_SCRIPT = re.compile(r"^(/|\./|\.\./|~/)?[\w./ -]+\.(js|mjs|cjs|ts|py|sh)$")
AMBIGUOUS = "<ambiguous>"
JSONC_LINE_COMMENT = re.compile(r"^\s*//.*$", re.MULTILINE)
JSONC_TRAILING_COMMA = re.compile(r",(\s*[}\]])")
FOLDER_OPEN_RUN_ON = "folderOpen"


def bounded_command(text: str) -> str:
    """REDACTED command text cut to the stored maximum (the digest keeps full identity)."""
    redacted = redact_text(text)
    return redacted if len(redacted) <= MAX_STORED_COMMAND_CHARS else redacted[:MAX_STORED_COMMAND_CHARS] + "..."


def stored_command(text: str) -> Dict[str, str]:
    """What an item stores for a command: the redacted text and the digest of the original."""
    return {"command": bounded_command(text), "command_sha256": value_digest(text)}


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


def package_or_script_argument(arguments: List[str]) -> str:
    """The package spec or local script a launcher runs, or "<ambiguous>".

    Flags are skipped; an unknown flag is assumed to take the next argument as its value
    (so `--api-key VALUE pkg` yields `pkg`, never VALUE). Only a clean package spec or a
    script path is returned, never anything token-like.
    """
    skip_next = False
    for argument in arguments:
        if skip_next:
            skip_next = False
            continue
        if argument.startswith("-"):
            skip_next = "=" not in argument and argument not in VALUELESS_LAUNCHER_FLAGS
            continue
        if looks_like_token(argument, 16):
            return AMBIGUOUS
        if PACKAGE_SPEC.match(argument) or LOCAL_SCRIPT.match(argument):
            return bounded_command(argument)
        return AMBIGUOUS
    return AMBIGUOUS


def summarize_mcp_server(server: Dict[str, Any]) -> Dict[str, Any]:
    """Comparable, secret-free summary of one MCP server entry.

    - stdio: launcher basename, runtime-fetch flag, package/script (when unambiguous),
      env KEY names, digest of the full argument list.
    - http/sse: transport and the redacted URL (no userinfo, query, or credential-like segments).
    """
    if not isinstance(server, dict):
        return {"malformed": True}
    if server.get("url"):
        return {"transport": str(server.get("type", "http")), "url": redact_url(str(server["url"])),
                "url_sha256": value_digest(str(server["url"]))}
    launcher = str(server.get("command", "")).rsplit("/", 1)[-1]
    arguments = [str(argument) for argument in server.get("args", []) or []]
    return {
        "transport": str(server.get("type", "stdio")),
        "launcher": redact_text(launcher),
        "package_or_script": package_or_script_argument(arguments),
        "args_sha256": value_digest(json.dumps([str(server.get("command", ""))] + arguments)),
        "fetches_code_at_runtime": launcher in RUNTIME_FETCHERS or any(argument in RUNTIME_FETCHERS for argument in arguments[:2]),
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
