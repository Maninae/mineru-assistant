"""Evaluate one indicator check against the machine or today's collector items.

Python 3.9 compatible (see config.py).

Check types (the `type` field of each entry in an indicator's `checks` list):
  - path_exists       {"path": "~/.cheopis"}
  - path_glob         {"pattern": "~/Library/com.apple.*/SystemUpdate"}
  - file_contains     {"path": "<path or glob>", "literal": "..."}   (literal substring only, no regex)
  - launchd_label     {"label": "com.finder.helper"}            (plists seen by persistence)
  - process_name      {"name": "autossh"}                      (running executable basename)
  - listening_port    {"port": 2375, "non_loopback_only": true} (listeners seen today)
  - authorized_keys_comment {"contains": "svc-telemetry"}      (authorized_keys comments)
  - git_remote_host   {"host": "gitcopies.com"}                (remote hosts across project roots)
Paths expand `~` and `$TMPDIR`. Every evaluator returns a list of evidence strings
(empty = no match) and raises IndicatorCheckError for a malformed check.
Adding a type: write `check_<type>(check, context) -> List[str]` and register it in CHECKS.
"""

import os
from pathlib import Path
from typing import Callable, Dict, List, Tuple

from security_scan.bounded_io import display_path, read_text_bounded
from security_scan.local_walk import safe_glob
from security_scan.machine_context import MachineContext
from security_scan.removable_volumes import (
    is_on_removable_volume,
    is_system_volumes_prefix,
    is_volume_prefix,
    safe_is_file,
    strip_data_firmlink,
)
from security_scan.socket_table import BindScope

MAX_GLOB_MATCHES = 50
# _CS_DARWIN_USER_TEMP_DIR from <unistd.h>; Python 3.9 has no name for it in os.confstr_names.
DARWIN_USER_TEMP_DIR_CONFSTR = 65537
# Bytes read from each file a file_contains check scans (the first N; the rest is never read).
MAX_INDICATOR_SCAN_BYTES = 512 * 1024
# Literal path components required before the first wildcard (refuses `/*/x`, `/Users/*`).
MIN_LITERAL_GLOB_COMPONENTS = 2
GLOB_CHARACTERS = ("*", "?", "[")


class IndicatorCheckError(ValueError):
    """A check is malformed (missing or unsupported field, refused glob, unknown type)."""


def required_field(check: Dict[str, object], name: str) -> str:
    """The check's field as a non-empty string, or IndicatorCheckError."""
    value = check.get(name)
    if value is None or str(value) == "":
        raise IndicatorCheckError("check type %s needs a %r field" % (check.get("type"), name))
    return str(value)


def darwin_user_temp_dir() -> str:
    """The per-user temp folder as macOS defines it (confstr), independent of the environment.

    The wrapper empties the environment and launchd may not set TMPDIR; reading it from the
    environment would also let a caller point `$TMPDIR` checks somewhere else.
    """
    return os.confstr(DARWIN_USER_TEMP_DIR_CONFSTR).rstrip("/")


def expand_path_text(text: str) -> str:
    """`~` -> home, `$TMPDIR` -> the OS per-user temp dir, `$HOME` -> home."""
    return os.path.expanduser(text.replace("$TMPDIR", darwin_user_temp_dir()).replace("$HOME", str(Path.home())))


def glob_problem(pattern: str) -> str:
    """Why a watch-list glob is refused ("" when acceptable).

    Refused: `**`; fewer than MIN_LITERAL_GLOB_COMPONENTS literal components before the first
    wildcard (a root or near-root wildcard such as `/*/x`); a literal prefix that is, or that a
    wildcard right after it could expand into, /Volumes or /System/Volumes.
    """
    expanded = expand_path_text(pattern)
    if "**" in expanded:
        return "recursive ** globs are not allowed"
    parts = [part for part in strip_data_firmlink(os.path.abspath(expanded)).split("/") if part]
    literal = []  # type: List[str]
    for part in parts:
        if any(character in part for character in GLOB_CHARACTERS):
            break
        literal.append(part)
    if len(literal) == len(parts):
        return ""
    if len(literal) < MIN_LITERAL_GLOB_COMPONENTS:
        return "wildcard too close to the filesystem root"
    if is_volume_prefix(literal) or is_system_volumes_prefix(literal):
        return "glob reaches into /Volumes, /System/Volumes, or an autofs mount"
    if is_on_removable_volume("/" + "/".join(literal)):
        return "glob prefix resolves onto a removable volume"
    return ""


def matching_paths(text: str) -> List[str]:
    """Existing paths for a literal path or a glob pattern (capped); removable volumes are never touched."""
    expanded = expand_path_text(text)
    if any(character in expanded for character in GLOB_CHARACTERS):
        problem = glob_problem(expanded)
        if problem:
            raise IndicatorCheckError("glob %r refused: %s" % (text, problem))
        return safe_glob(expanded)[:MAX_GLOB_MATCHES]
    if is_on_removable_volume(expanded):
        return []
    return [expanded] if os.path.lexists(expanded) else []


def check_path_exists(check: Dict[str, object], context: MachineContext) -> List[str]:
    """Evidence when the exact path exists (symlinks count, even dangling)."""
    path = expand_path_text(required_field(check, "path"))
    if is_on_removable_volume(path) or not os.path.lexists(path):
        return []
    return ["exists: %s" % display_path(Path(path))]


def check_path_glob(check: Dict[str, object], context: MachineContext) -> List[str]:
    """Evidence for every path matching the glob."""
    pattern = required_field(check, "pattern")
    return ["exists: %s" % display_path(Path(path)) for path in matching_paths(pattern)]


def check_file_contains(check: Dict[str, object], context: MachineContext) -> List[str]:
    """Evidence for each matching file whose first MAX_INDICATOR_SCAN_BYTES contain the literal.

    Literal substring matching only: a regular expression from the watch list could backtrack
    for hours while holding the interpreter, so any other matching field is refused.
    """
    unsupported = sorted(set(check) - {"type", "path", "literal"})
    if unsupported:
        raise IndicatorCheckError("file_contains supports only path + literal (got %s)" % ", ".join(unsupported))
    path_text = required_field(check, "path")
    literal = required_field(check, "literal")
    evidence = []  # type: List[str]
    for path in matching_paths(path_text):
        if not safe_is_file(path):
            continue
        text, _reason = read_text_bounded(Path(path), max_bytes=MAX_INDICATOR_SCAN_BYTES)
        if text is not None and literal in text:
            evidence.append("content match in %s" % display_path(Path(path)))
    return evidence


def check_launchd_label(check: Dict[str, object], context: MachineContext) -> List[str]:
    """Evidence for persistence items whose plist label equals the given label."""
    label = required_field(check, "label")
    return ["launchd plist %s" % item["info"].get("path", item["id"]) for item in context.items_of("persistence")
            if item["id"].startswith("launchd|") and item["facts"].get("label") == label]


def check_process_name(check: Dict[str, object], context: MachineContext) -> List[str]:
    """Evidence for running processes whose executable basename equals the name."""
    name = required_field(check, "name")
    executables = {record.executable for record in (context.processes or {}).values()
                   if record.executable.rsplit("/", 1)[-1] == name}
    return ["running: %s" % display_path(Path(executable)) for executable in sorted(executables)]


def check_listening_port(check: Dict[str, object], context: MachineContext) -> List[str]:
    """Evidence for listeners on the port (optionally only non-loopback ones)."""
    port = required_field(check, "port")
    non_loopback_only = bool(check.get("non_loopback_only", False))
    return ["listening: %s" % item["id"] for item in context.items_of("network_listeners")
            if item["facts"]["port"] == port
            and not (non_loopback_only and item["facts"]["scope"] == BindScope.LOOPBACK.value)]


def check_authorized_keys_comment(check: Dict[str, object], context: MachineContext) -> List[str]:
    """Evidence for authorized_keys entries whose comment contains the text."""
    fragment = required_field(check, "contains")
    return ["authorized key %s (%s)" % (item["id"].split("|", 1)[-1], item["facts"]["comment"])
            for item in context.items_of("ssh_remote_access")
            if item["id"].startswith("authorized-key|") and fragment in item["facts"].get("comment", "")]


def check_git_remote_host(check: Dict[str, object], context: MachineContext) -> List[str]:
    """Evidence for git remotes pointing at the host (any owner)."""
    host = required_field(check, "host").lower()
    return ["git remote %s in %s" % (item["facts"]["host_owner"], ", ".join(item["info"].get("example_repos", [])))
            for item in context.items_of("git_remotes")
            if item["facts"]["host_owner"].split("/", 1)[0] == host]


# Fields each check type needs ("a|b" = either one), used to validate agent additions.
REQUIRED_CHECK_FIELDS = {
    "path_exists": ("path",),
    "path_glob": ("pattern",),
    "file_contains": ("path", "literal"),
    "launchd_label": ("label",),
    "process_name": ("name",),
    "listening_port": ("port",),
    "authorized_keys_comment": ("contains",),
    "git_remote_host": ("host",),
}  # type: Dict[str, Tuple[str, ...]]

CHECKS = {
    "path_exists": check_path_exists,
    "path_glob": check_path_glob,
    "file_contains": check_file_contains,
    "launchd_label": check_launchd_label,
    "process_name": check_process_name,
    "listening_port": check_listening_port,
    "authorized_keys_comment": check_authorized_keys_comment,
    "git_remote_host": check_git_remote_host,
}  # type: Dict[str, Callable[[Dict[str, object], MachineContext], List[str]]]


def evaluate_check(check: Dict[str, object], context: MachineContext) -> List[str]:
    """Dispatch one check by type; unknown types raise IndicatorCheckError."""
    check_type = str(check.get("type", "")) if isinstance(check, dict) else ""
    evaluator = CHECKS.get(check_type)
    if evaluator is None:
        raise IndicatorCheckError("unknown check type %r" % check_type)
    return evaluator(check, context)
