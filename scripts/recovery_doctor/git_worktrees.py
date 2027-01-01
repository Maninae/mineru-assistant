"""Git worktrees under the configured roots: discovery, dirt, and object health. Never writes.

Python 3.9 compatible. Every git call is bounded, ignores the caller's GIT_* variables, takes no
optional locks, and turns off fsmonitor (a repo's config can name a program there).
Symlinked folders and anything under /Volumes are skipped: a removable volume can raise a
permission dialog and hang a background job.
"""

import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from health_watchdog.subprocess_deadline import CommandOutcome, run_with_deadline
from recovery_doctor.settings import (
    GIT_COMMAND_DEADLINE_SECONDS, GIT_FSCK_DEADLINE_SECONDS, GIT_FSCK_TOTAL_BUDGET_SECONDS,
)

GIT_BIN_CANDIDATES = ("/opt/homebrew/bin/git", "/usr/local/bin/git", "/usr/bin/git")
REMOVABLE_ROOT = "/Volumes/"
# The empty tree is built into git; fsck calls it missing in repositories that never stored it.
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
WIP_REF_PREFIX = "refs/wip/"


@dataclass
class DirtyWorktree:
    """One worktree with uncommitted changes."""

    path: str
    branch: str
    changed_files: int
    newest_snapshot: str = ""


def git_binary() -> str:
    """First installed git."""
    return next((path for path in GIT_BIN_CANDIDATES if os.path.exists(path)), GIT_BIN_CANDIDATES[-1])


def git_environment(extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Our environment without GIT_* leftovers, never prompting, never taking optional locks."""
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "en_US.UTF-8"})
    environment.update(extra or {})
    return environment


def git(
    worktree: str, arguments: List[str], extra_env: Optional[Dict[str, str]] = None,
    stdin_text: Optional[str] = None, deadline: float = GIT_COMMAND_DEADLINE_SECONDS,
) -> CommandOutcome:
    """`git -C <worktree> <arguments>` under a deadline."""
    return run_with_deadline([git_binary(), "-C", worktree, "-c", "core.fsmonitor=false"] + arguments, deadline,
                             env=git_environment(extra_env), stdin_text=stdin_text)


def discover_worktrees(roots: Iterable[Path]) -> List[str]:
    """Checkouts directly under each root, plus the linked worktrees they list elsewhere."""
    found = []  # type: List[str]
    for root in roots:
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_symlink() or not (child / ".git").exists():
                continue
            found.append(str(child))
            if (child / ".git").is_dir():
                listing = git(str(child), ["worktree", "list", "--porcelain"])
                found.extend(line[len("worktree "):] for line in listing.stdout.splitlines()
                             if line.startswith("worktree "))
    usable = [path for path in dict.fromkeys(found) if not path.startswith(REMOVABLE_ROOT)]
    return [path for path in usable if os.path.isdir(path)]


def branch_slug(worktree: str) -> str:
    """Branch name, or `detached-<folder>` so two detached worktrees never share a ref name."""
    branch = git(worktree, ["symbolic-ref", "--quiet", "--short", "HEAD"]).stdout.strip()
    if branch:
        return branch
    folder = "".join(char if char.isalnum() or char in "-_" else "-" for char in os.path.basename(worktree))
    return "detached-" + (folder.strip("-") or "worktree")


def snapshot_refs(worktree: str, slug: str) -> List[str]:
    """This branch's own snapshots, newest first (`feature/x` refs are not `feature`'s)."""
    prefix = WIP_REF_PREFIX + slug + "/"
    listing = git(worktree, ["for-each-ref", "--format=%(refname)", "--sort=-refname", prefix])
    return [ref for ref in listing.stdout.splitlines() if ref.startswith(prefix) and "/" not in ref[len(prefix):]]


def newest_snapshot_ref(worktree: str, slug: str) -> str:
    """Newest refs/wip/<slug>/<ts> ("" when there is none)."""
    return next(iter(snapshot_refs(worktree, slug)), "")


def dirty_worktrees(worktrees: List[str]) -> List[DirtyWorktree]:
    """Worktrees with staged, unstaged, or untracked changes."""
    dirty = []  # type: List[DirtyWorktree]
    for path in worktrees:
        status = git(path, ["status", "--porcelain"])
        changed = len([line for line in status.stdout.splitlines() if line.strip()])
        if status.succeeded and changed:
            slug = branch_slug(path)
            dirty.append(DirtyWorktree(path, slug, changed, newest_snapshot_ref(path, slug)))
    return dirty


def damaged_repositories(worktrees: List[str], clock: Callable[[], float] = time.monotonic) -> List[str]:
    """One line per repository whose `git fsck --connectivity-only` reports errors (power loss can
    leave empty object files); repositories past the total time budget are named as unchecked."""
    problems = []  # type: List[str]
    started, seen, unchecked = clock(), set(), 0
    for path in worktrees:
        common = git(path, ["rev-parse", "--path-format=absolute", "--git-common-dir"]).stdout.strip()
        if not common or common in seen:
            continue
        seen.add(common)
        if clock() - started > GIT_FSCK_TOTAL_BUDGET_SECONDS:
            unchecked += 1
            continue
        check = git(path, ["fsck", "--connectivity-only", "--no-dangling", "--no-progress"],
                    deadline=GIT_FSCK_DEADLINE_SECONDS)
        if check.status == "timeout":
            unchecked += 1
        elif not check.succeeded:
            lines = [line for line in (check.stderr + check.stdout).splitlines()
                     if line.strip() and not line.startswith("dangling ")]
            real = [line for line in lines if EMPTY_TREE not in line]
            if real or not lines:
                problems.append("%s: %s" % (path, real[0] if real else "git fsck exit %s" % check.returncode))
    if unchecked:
        problems.append("%d repositories not checked (time limit)" % unchecked)
    return problems
