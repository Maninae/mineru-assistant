"""Local files that hook commands and launchd jobs actually execute, hashed so a rewrite is a finding.

Python 3.9 compatible (see config.py).

A hook that runs `bash .claude/hooks/start.sh` never changes when only start.sh is
rewritten, so the script itself must be inventoried. For each simple command (split on
`;`, `&&`, `||`, `|`, `&`), leading `NAME=value` assignments are skipped; the program is
recorded when it is a path, and when it is an interpreter (bash, sh, zsh, python, node,
osascript, ...) the first non-flag argument is the script. `-c`/`-e` inline code and
`python -m module` have no script file. Relative paths resolve against the hook's project
directory or the plist's WorkingDirectory. Files on removable volumes are never touched.

Each file becomes `script|<path>` with facts sha256, mode, owner (self / root / uid:N);
a world-writable file or parent directory is a `high` rule violation.
"""

import os
import shlex
import stat
from pathlib import Path
from typing import List, Optional

from security_scan.bounded_io import display_path, sha256_of_executable
from security_scan.model import CollectorResult, make_item, make_violation
from security_scan.removable_volumes import resolved_real_path

INTERPRETER_NAMES = frozenset({
    "bash", "sh", "zsh", "dash", "ksh", "fish", "python", "python3", "node", "deno", "bun",
    "osascript", "ruby", "perl", "php", "tsx", "ts-node",
})
INLINE_CODE_FLAGS = frozenset({"-c", "-e", "--eval", "-m", "-p", "--print"})
COMMAND_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "(", ")", "|&", ";;"})
PATH_VARIABLES = ("${CLAUDE_PLUGIN_ROOT}", "$CLAUDE_PLUGIN_ROOT", "${CLAUDE_PROJECT_DIR}", "$CLAUDE_PROJECT_DIR")
WORLD_WRITABLE = stat.S_IWOTH


def interpreter_name(program: str) -> str:
    """Basename without version suffix: /opt/homebrew/bin/python3.12 -> python3."""
    name = os.path.basename(program)
    for interpreter in sorted(INTERPRETER_NAMES, key=len, reverse=True):
        if name == interpreter or (name.startswith(interpreter) and name[len(interpreter):].replace(".", "").isdigit()):
            return interpreter
    return name


def file_arguments(words: List[str]) -> List[str]:
    """Program (when it is a path) and the interpreter's script argument, for one simple command."""
    words = [word for word in words]
    while words and "=" in words[0] and not words[0].startswith(("/", ".", "~")) and words[0].split("=", 1)[0].isidentifier():
        words.pop(0)
    if not words:
        return []
    found = [words[0]] if "/" in words[0] else []
    if interpreter_name(words[0]) in INTERPRETER_NAMES:
        for word in words[1:]:
            if word in INLINE_CODE_FLAGS:
                break
            if not word.startswith("-"):
                found.append(word)
                break
    return found


def resolve_local_file(word: str, base_dir: Optional[Path]) -> Optional[Path]:
    """Existing regular file for a word (`~` expanded, relative to base_dir, symlinks and `..` resolved
    component-wise), never on a removable volume."""
    expanded = os.path.expanduser(word)
    if not expanded.startswith("/"):
        if base_dir is None:
            return None
        expanded = os.path.join(str(base_dir), expanded)
    # Resolve component by component (links first, then `..`), as the kernel does: a textual
    # normpath would turn `link/../x` into the wrong file.
    resolved = resolved_real_path(expanded)
    if resolved is None:
        return None
    path = Path(resolved)
    if not path.is_file():
        return None
    return path


def local_files_in_command(command: str, base_dir: Optional[Path]) -> List[Path]:
    """Local files a shell command line executes (see module docstring); [] when it cannot be parsed."""
    for variable in PATH_VARIABLES:
        command = command.replace(variable, str(base_dir) if base_dir else variable)
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return []
    found, segment = [], []  # type: List[Path], List[str]
    for token in tokens + [";"]:
        if token in COMMAND_SEPARATORS:
            for word in file_arguments(segment):
                path = resolve_local_file(word, base_dir)
                if path is not None and path not in found:
                    found.append(path)
            segment = []
        else:
            segment.append(token)
    return found


def local_files_in_argv(arguments: List[str], working_directory: Optional[Path]) -> List[Path]:
    """Local files a launchd ProgramArguments list executes (program + interpreter script)."""
    found = []  # type: List[Path]
    for word in file_arguments([str(argument) for argument in arguments]):
        path = resolve_local_file(word, working_directory)
        if path is not None and path not in found:
            found.append(path)
    return found


def owner_label(uid: int) -> str:
    """self / root / uid:N (no account names stored)."""
    if uid == os.getuid():
        return "self"
    return "root" if uid == 0 else "uid:%d" % uid


def add_script_items(paths: List[Path], source: str, alert_high: bool, result: CollectorResult) -> None:
    """One `script|<path>` item per file, plus a violation when the file or its folder is world-writable."""
    known = {item["id"] for item in result.items}
    for path in paths:
        shown = display_path(path)
        item_id = "script|%s" % shown
        if item_id in known:
            continue
        known.add(item_id)
        try:
            file_stat = os.stat(str(path))
            parent_stat = os.stat(str(path.parent))
            digest = sha256_of_executable(path)
        except OSError as read_error:
            result.errors.append("cannot hash %s: %s" % (shown, type(read_error).__name__))
            continue
        result.items.append(make_item(item_id, source, facts={
            "sha256": digest, "mode": "%04o" % stat.S_IMODE(file_stat.st_mode), "owner": owner_label(file_stat.st_uid),
        }, alert_high=alert_high))
        if file_stat.st_mode & WORLD_WRITABLE or parent_stat.st_mode & WORLD_WRITABLE:
            result.violations.append(make_violation(
                "referenced_script_world_writable", shown,
                "%s runs from a world-writable %s: any local user can replace what it executes" % (
                    shown, "file" if file_stat.st_mode & WORLD_WRITABLE else "folder"),
                {"mode": "%04o" % stat.S_IMODE(file_stat.st_mode), "folder_mode": "%04o" % stat.S_IMODE(parent_stat.st_mode)}))
