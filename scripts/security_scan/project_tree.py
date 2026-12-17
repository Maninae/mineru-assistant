"""One bounded walk of the project roots, collecting every file the collectors care about.

Python 3.9 compatible (see config.py).

The walk is shared so `~/Developer` is traversed once per scan, not once per collector:
  - agent config: `.claude/settings*.json`, `.gemini/settings.json`, `.cursor/rules/*`,
    `.vscode/tasks.json`, `.github/setup.js`, `.mcp.json`
  - git: each repo's `.git/config` (a `.git` FILE marks a worktree and is skipped)
  - secrets hygiene: `.env` / `.env.*` files
  - Python: virtualenv roots (their site-packages are searched for `.pth` files later)

Gotchas:
  - Symlinks are never followed or even stat'ed (a symlink can point at an external
    volume or a huge tree; see local_walk); roots on a removable volume are skipped; depth is capped; heavy dirs (node_modules, venvs, .git,
    build output) are pruned but venv roots are still recorded.
  - Agent worktrees (`.claude/worktrees`, `.worktrees`) are pruned: they are
    checkouts of a repo that is already walked, and they appear and vanish daily.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Tuple

from security_scan.local_walk import walk_without_following
from security_scan.removable_volumes import is_on_removable_volume, safe_is_dir
from security_scan.config import (
    PRUNED_DIRECTORY_NAMES,
    PRUNED_DIRECTORY_PATHS_SUFFIXES,
    VENV_DIRECTORY_NAMES,
)

AGENT_SETTINGS_DIRS = (".claude", ".gemini")
ENV_FILE_PREFIX = ".env"
ENV_FILE_EXAMPLE_SUFFIXES = (".example", ".sample", ".template", ".dist")


@dataclass
class ProjectTree:
    """Paths found under the project roots, grouped by what reads them."""

    roots: List[Path] = field(default_factory=list)
    claude_settings_files: List[Path] = field(default_factory=list)
    gemini_settings_files: List[Path] = field(default_factory=list)
    cursor_rule_files: List[Path] = field(default_factory=list)
    vscode_task_files: List[Path] = field(default_factory=list)
    github_setup_js_files: List[Path] = field(default_factory=list)
    mcp_json_files: List[Path] = field(default_factory=list)
    git_config_files: List[Path] = field(default_factory=list)
    env_files: List[Path] = field(default_factory=list)
    venv_roots: List[Path] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    directories_visited: int = 0


def is_pruned_path(path_parts: Tuple[str, ...]) -> bool:
    """True when a directory's trailing path parts match a pruned suffix (e.g. .claude/worktrees)."""
    for suffix in PRUNED_DIRECTORY_PATHS_SUFFIXES:
        if len(path_parts) >= len(suffix) and tuple(path_parts[-len(suffix):]) == suffix:
            return True
    return False


def is_env_file(name: str) -> bool:
    """`.env`, `.env.local`, ... but not `.env.example` style templates."""
    if name != ENV_FILE_PREFIX and not name.startswith(ENV_FILE_PREFIX + "."):
        return False
    return not name.endswith(ENV_FILE_EXAMPLE_SUFFIXES)


def record_directory_files(tree: ProjectTree, directory: Path, file_names: List[str]) -> None:
    """Sort the interesting files of one directory into the tree's buckets."""
    parent_name = directory.name
    for name in file_names:
        path = directory / name
        if parent_name == ".claude" and name.startswith("settings") and name.endswith(".json"):
            tree.claude_settings_files.append(path)
        elif parent_name == ".gemini" and name == "settings.json":
            tree.gemini_settings_files.append(path)
        elif parent_name == "rules" and directory.parent.name == ".cursor":
            tree.cursor_rule_files.append(path)
        elif parent_name == ".vscode" and name == "tasks.json":
            tree.vscode_task_files.append(path)
        elif parent_name == ".github" and name == "setup.js":
            tree.github_setup_js_files.append(path)
        elif name == ".mcp.json":
            tree.mcp_json_files.append(path)
        elif is_env_file(name):
            tree.env_files.append(path)


def walk_project_roots(roots: List[Path], max_depth: int) -> ProjectTree:
    """Walk each existing root to max_depth, collecting paths; unreadable dirs become errors.

    Args:
        roots: directories to walk (missing ones are skipped silently).
        max_depth: directory levels below a root to descend (root itself = 0).
    Returns:
        The populated ProjectTree.
    """
    tree = ProjectTree()
    for root in roots:
        if is_on_removable_volume(root):
            tree.notes.append("skipped project root on a removable volume: %s" % root)
        elif safe_is_dir(root):
            tree.roots.append(root)
    for root in tree.roots:
        root_depth = len(root.parts)

        def remember_error(walk_error: OSError) -> None:
            tree.errors.append("cannot list %s: %s" % (walk_error.filename, walk_error.strerror))

        for directory, subdirectory_names, file_names, _links in walk_without_following(root, remember_error):
            tree.directories_visited += 1
            depth = len(directory.parts) - root_depth
            if ".git" in subdirectory_names and (directory / ".git" / "config").is_file():
                tree.git_config_files.append(directory / ".git" / "config")
            record_directory_files(tree, directory, file_names)
            kept = []  # type: List[str]
            for name in subdirectory_names:
                child = directory / name
                if name in VENV_DIRECTORY_NAMES:
                    tree.venv_roots.append(child)
                if name in PRUNED_DIRECTORY_NAMES or is_pruned_path(child.parts):
                    continue
                if depth + 1 > max_depth and name not in AGENT_SETTINGS_DIRS + (".cursor", ".vscode", ".github"):
                    continue
                if depth + 1 > max_depth + 2:
                    continue
                kept.append(name)
            subdirectory_names[:] = kept
    return tree
