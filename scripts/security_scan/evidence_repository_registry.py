"""Which git repositories existed on earlier days: the evidence step's own record, so a new repository cannot pass as old.

Python 3.9 compatible (see config.py).

A repository's own dates are no proof of age: commit and reflog times are author-written and a
`.git` folder's creation time can be set back with `touch`. So every run of the evidence step walks
the evidence roots (bounded, never following links, never onto a removable volume), and records
each repository's work-tree path with the first date it was seen, in
`cache/security-scan/evidence/known-repositories.json`. A repository is ESTABLISHED for a window
only when it was recorded on a day before the window starts.

- The file lives in the evidence folder, so the trigger fingerprints it around the agent step.
- Residual: a same-user process can edit it between runs, or plant a repository and wait a day
  before using it; the commit grade's caveat says commits are not proof of who made them.
- The first run after install records everything as of that day, so nothing is established
  until the next day's windows.
"""

import json
import time
from pathlib import Path
from typing import Dict, List

from security_scan.evidence_git_format import GitReadError, local_kind, read_regular_file, resolved_local_path
from security_scan.evidence_git_history import Deadline
from security_scan.local_walk import walk_without_following

REGISTRY_FILE_NAME = "known-repositories.json"
MAX_REGISTRY_BYTES = 4 * 1024 * 1024
MAX_WALK_DEPTH = 4
MAX_DIRECTORIES_VISITED = 20000
SKIPPED_WALK_NAMES = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".tox", "build", "dist",
                                "Library", ".Trash"})


def load_registry(path: Path) -> Dict[str, str]:
    """{work-tree path: first-seen date}; empty (nothing established) when missing or unreadable."""
    if local_kind(path) != "file":
        return {}
    try:
        loaded = json.loads(read_regular_file(path, MAX_REGISTRY_BYTES).decode("utf-8", "replace"))
    except (GitReadError, OSError, ValueError, RecursionError):
        return {}
    repositories = loaded.get("repositories") if isinstance(loaded, dict) else None
    if not isinstance(repositories, dict):
        return {}
    return {str(key): str(value) for key, value in repositories.items() if isinstance(value, str) and len(value) == 10}


def discover_repositories(roots: List[Path], deadline: Deadline) -> List[str]:
    """Resolved work-tree paths of repositories under the roots (bounded walk, links never followed)."""
    found = []  # type: List[str]
    visited = 0
    for root in roots:
        resolved_root = resolved_local_path(root)
        if resolved_root is None or local_kind(resolved_root) != "dir":
            continue
        base_depth = len(resolved_root.parts)
        for directory, subdirectory_names, file_names, _links in walk_without_following(resolved_root):
            deadline.check()
            visited += 1
            if visited > MAX_DIRECTORIES_VISITED:
                return found
            if ".git" in subdirectory_names or ".git" in file_names:
                found.append(str(directory))
            if len(directory.parts) - base_depth >= MAX_WALK_DEPTH:
                subdirectory_names[:] = []
            else:
                subdirectory_names[:] = [name for name in subdirectory_names if name not in SKIPPED_WALK_NAMES]
    return found


def updated_registry(registry: Dict[str, str], repositories: List[str], today: str) -> Dict[str, str]:
    """The registry with every repository seen today added (existing first-seen dates kept)."""
    merged = dict(registry)
    for repository in repositories:
        merged.setdefault(repository, today)
    return merged


def is_established(registry: Dict[str, str], work_tree: Path, window_start: float) -> bool:
    """True when the repository was recorded on a day before the window's start day."""
    resolved = resolved_local_path(work_tree)
    first_seen = registry.get(str(resolved)) if resolved is not None else None
    return first_seen is not None and first_seen < time.strftime("%Y-%m-%d", time.localtime(window_start))


def registry_payload(registry: Dict[str, str]) -> bytes:
    """The bytes written for the registry file."""
    return (json.dumps({"schema": 1, "repositories": dict(sorted(registry.items()))}, indent=1) + "\n").encode("utf-8")


def registry_path(evidence_dir: Path) -> Path:
    """Where the registry lives."""
    return evidence_dir / REGISTRY_FILE_NAME

