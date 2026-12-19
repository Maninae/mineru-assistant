"""Commit-history evidence for a changed file or folder: which commits in the window account for today's bytes.

Python 3.9 compatible (see config.py). Plain rules, no model judgment.

- "In the window" = reachable from HEAD now but not from where HEAD was at the window start (read
  from the reflog). With no usable reflog, commits whose committer time is inside the window.
- A single file is covered FULLY when today's bytes equal HEAD's blob, a commit in the window
  changed that path, and the approved bytes (when the baseline has them) equal the blob before
  those commits. Anything less that still involves such a commit is PARTIAL.
- A folder (a skill) is covered FULLY when the scanner's own tree digest, recomputed from git
  trees, equals today's digest at HEAD and the approved digest at the window start. Otherwise the
  changed files are counted: N changed by commits, K changed with no commit.
- Commit and reflog times are written by whoever makes the commit, so a back-dated commit is
  possible; the output says so next to the grade (intent_evidence.CAVEATS).
- A repository that is not ESTABLISHED (evidence_repository_registry: recorded by the evidence step
  on an earlier day), or whose root commit or first reflog line falls inside the window, never gives
  FULL coverage: anyone can `git init` around a planted file and back-date its dates.
- Commits made by the workspace's automatic backup job (subject AUTOMATIC_COMMIT_SUBJECT) never
  count: it commits whatever is on disk, planted files included.
"""

import hashlib
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from security_scan.agent_tree_hashing import SKIPPED_TREE_NAMES
from security_scan.config import MAX_FILES_PER_HASHED_TREE, MAX_HASHED_FILE_BYTES
from security_scan.evidence_git_objects import (
    ZERO_SHA,
    Commit,
    GitReadError,
    GitRepository,
    ReflogEntry,
    git_blob_id,
    local_kind,
    read_regular_file,
    resolved_local_path,
)
from security_scan.local_walk import walk_without_following

# scripts/git-backup-workspace.sh commits everything daily with this subject.
AUTOMATIC_COMMIT_SUBJECT = re.compile(r"\ADaily backup: \d{4}-\d{2}-\d{2}\Z")
MAX_WINDOW_COMMITS = 400
MAX_ANCESTOR_COMMITS = 2000
# Without a reflog anchor, walking stops at commits this much older than the window start.
HISTORY_SLACK_SECONDS = 30 * 24 * 3600
MAX_COMPARED_FILE_BYTES = 16 * 1024 * 1024
MAX_FOLDER_FILES = 2000
MAX_LISTED_COMMITS = 5
GITLINK_MODE = "160000"
SYMLINK_MODE = "120000"
TREE_MODE = "40000"
COVERAGE_FULL = "full"
COVERAGE_PARTIAL = "partial"
COVERAGE_NONE = "none"


class Deadline:
    """A wall-clock deadline shared by the evidence step's loops."""

    def __init__(self, seconds: float) -> None:
        self.ends_at = time.monotonic() + seconds

    def check(self) -> None:
        """Raise TimeoutError once the deadline has passed."""
        if time.monotonic() > self.ends_at:
            raise TimeoutError("intent evidence deadline reached")


@dataclass
class WindowHistory:
    """HEAD now, HEAD at the window start, and the commits that arrived in between (newest first)."""

    head: str
    old_head: Optional[str]
    new_commits: List[Commit]
    head_moves: List[Tuple[str, str]]
    basis: str
    truncated: bool = False
    repository_is_new: bool = False


@dataclass
class CommitCoverage:
    """What commit history says about one finding."""

    coverage: str
    lines: List[str] = field(default_factory=list)
    commits: List[Commit] = field(default_factory=list)
    gaps: List[str] = field(default_factory=list)


def find_repository(path: Path, allowed_roots: List[Path]) -> Optional[Tuple[GitRepository, str]]:
    """(repository, path relative to its work tree) for a path inside an allowed root, else None.

    The search walks up from the path and never leaves the allowed root it started in, so a `.git`
    planted next to a file outside the configured roots is never consulted.
    """
    resolved = resolved_local_path(path)
    if resolved is None:
        return None
    for root in allowed_roots:
        root_resolved = resolved_local_path(root)
        if root_resolved is None or (resolved != root_resolved and root_resolved not in resolved.parents):
            continue
        for candidate in [resolved.parent] + list(resolved.parent.parents):
            if local_kind(candidate / ".git") not in ("missing", "removable-volume"):
                return GitRepository.at(candidate), str(resolved.relative_to(candidate))
            if candidate == root_resolved:
                break
    return None


def repository_created_in_window(history_commits: List[Commit], reflog_first: Optional[ReflogEntry],
                                 window_start: float) -> bool:
    """True when the repository's own history starts inside the window (root commit or first reflog line)."""
    if any(not commit.parents for commit in history_commits):
        return True
    return reflog_first is not None and reflog_first.old == ZERO_SHA and reflog_first.time >= window_start


def ancestors_of(repository: GitRepository, start: str, deadline: Deadline, limit: int) -> Set[str]:
    """Commit ids reachable from `start` (bounded; missing objects end that branch of the walk)."""
    seen = set()  # type: Set[str]
    stack = [start]
    while stack and len(seen) < limit:
        deadline.check()
        sha = stack.pop()
        if sha in seen:
            continue
        seen.add(sha)
        try:
            stack.extend(repository.commit(sha).parents)
        except GitReadError:
            continue
    return seen


def window_history(repository: GitRepository, window_start: float, deadline: Deadline,
                   established: bool = False) -> WindowHistory:
    """Commits that arrived on HEAD since the window start (see module docstring).

    established: the registry recorded this repository before the window (otherwise it counts as new).
    """
    head = repository.resolve_ref("HEAD")
    if not head:
        raise GitReadError("HEAD does not point at a commit")
    reflog = repository.reflog()
    before = [entry for entry in reflog if entry.time <= window_start]
    after = [entry for entry in reflog if entry.time > window_start]
    old_head = None  # type: Optional[str]
    if before:
        old_head = before[-1].new
    elif after and after[0].old != ZERO_SHA:
        old_head = after[0].old
    head_moves = [(time.strftime("%Y-%m-%d %H:%M", time.localtime(entry.time)), entry.message)
                  for entry in after][-MAX_LISTED_COMMITS:]
    excluded = ancestors_of(repository, old_head, deadline, MAX_ANCESTOR_COMMITS) if old_head else set()
    basis = "reflog" if old_head else "commit time"
    commits = []  # type: List[Commit]
    seen = set()  # type: Set[str]
    stack = [head]
    truncated = False
    while stack:
        deadline.check()
        sha = stack.pop()
        if sha in seen or sha in excluded:
            continue
        seen.add(sha)
        if len(commits) >= MAX_WINDOW_COMMITS:
            truncated = True
            break
        try:
            commit = repository.commit(sha)
        except GitReadError:
            truncated = True
            continue
        if old_head is None and commit.committer_time < window_start:
            continue
        if old_head is not None and commit.committer_time < window_start - HISTORY_SLACK_SECONDS:
            truncated = True
            continue
        commits.append(commit)
        stack.extend(commit.parents)
    commits.sort(key=lambda commit: commit.committer_time, reverse=True)
    return WindowHistory(head=head, old_head=old_head, new_commits=commits, head_moves=head_moves, basis=basis,
                         truncated=truncated,
                         repository_is_new=(not established or repository_created_in_window(
                             commits, reflog[0] if reflog else None, window_start)))


def entry_id(repository: GitRepository, commit_sha: Optional[str], relative_path: str) -> Optional[str]:
    """Object id at a path in a commit (None when the commit or path is absent or unreadable)."""
    if not commit_sha:
        return None
    try:
        entry = repository.entry_at(repository.commit(commit_sha).tree, relative_path)
    except GitReadError:
        return None
    return entry.sha if entry is not None else None


def tree_entry_id(repository: GitRepository, tree_sha: Optional[str], relative_path: str) -> Optional[str]:
    """Object id at a path below a tree (None when the tree or path is absent or unreadable)."""
    if not tree_sha:
        return None
    try:
        entry = repository.entry_at(tree_sha, relative_path)
    except GitReadError:
        return None
    return entry.sha if entry is not None else None


def is_automatic(commit: Commit) -> bool:
    """A commit made by the workspace's backup job (never counted as evidence)."""
    return bool(AUTOMATIC_COMMIT_SUBJECT.match(commit.subject))


def commits_changing(repository: GitRepository, history: WindowHistory, relative_path: str) -> List[Commit]:
    """Window commits whose object at `relative_path` differs from their first parent's (merges skipped)."""
    changing = []  # type: List[Commit]
    for commit in history.new_commits:
        if len(commit.parents) > 1:
            continue
        parent = commit.parents[0] if commit.parents else None
        if entry_id(repository, commit.sha, relative_path) != entry_id(repository, parent, relative_path):
            changing.append(commit)
    return changing


def before_commit(history: WindowHistory, changing: List[Commit]) -> Optional[str]:
    """The commit representing "before the window": HEAD at the window start, else the oldest change's parent."""
    if history.old_head:
        return history.old_head
    oldest = changing[-1] if changing else None
    return oldest.parents[0] if oldest is not None and oldest.parents else None


def read_disk_bytes(path: Path) -> Optional[bytes]:
    """Bytes of a regular, non-symlink file (None when unreadable or over the comparison bound)."""
    try:
        return read_regular_file(path, MAX_COMPARED_FILE_BYTES)
    except (GitReadError, OSError):
        return None


def pushed_hint(repository: GitRepository, commit_sha: str, deadline: Deadline) -> bool:
    """True when a remote-tracking ref already contains the commit (a local hint only; refs are files too)."""
    for tip in repository.remote_tracking_tips():
        if commit_sha in ancestors_of(repository, tip, deadline, MAX_WINDOW_COMMITS):
            return True
    return False


def file_coverage(repository: GitRepository, history: WindowHistory, relative_path: str, disk_path: Path,
                  approved_sha256: Optional[str], deadline: Deadline) -> CommitCoverage:
    """Commit coverage for one file (see module docstring for FULL vs PARTIAL)."""
    every_change = commits_changing(repository, history, relative_path)
    changing = [commit for commit in every_change if not is_automatic(commit)]
    disk_bytes = read_disk_bytes(disk_path)
    head_id = entry_id(repository, history.head, relative_path)
    matches_head = disk_bytes is not None and head_id is not None and git_blob_id(disk_bytes) == head_id
    before_id = entry_id(repository, before_commit(history, changing), relative_path)
    if approved_sha256 is None:
        before_matches = before_id is None
    else:
        try:
            before_matches = before_id is not None and hashlib.sha256(repository.blob(before_id)).hexdigest() == approved_sha256
        except GitReadError:
            before_matches = False
    result = CommitCoverage(coverage=COVERAGE_NONE, commits=changing[:MAX_LISTED_COMMITS])
    result.lines.append("today's bytes %s the committed version at HEAD" % ("match" if matches_head else "do NOT match"))
    if changing:
        result.lines.append("%d commit(s) in the window changed this file" % len(changing))
    if approved_sha256 is not None:
        result.lines.append("the approved version %s the version before those commits" % (
            "matches" if before_matches else "does NOT match"))
    if not matches_head:
        result.gaps.append("today's file differs from every commit checked (uncommitted edit or untracked)")
    if len(every_change) > len(changing):
        result.gaps.append("%d automatic backup commit(s) changed this file; those never count" % (
            len(every_change) - len(changing)))
    if not changing:
        result.gaps.append("no commit in the window changed this file")
    if approved_sha256 is not None and not before_matches:
        result.gaps.append("the approved version was not found at the start of the window")
    if history.repository_is_new:
        result.gaps.append("the repository is new: not recorded before the window, or its history starts in it")
    if matches_head and changing and before_matches and not history.repository_is_new:
        result.coverage = COVERAGE_FULL
    elif changing:
        result.coverage = COVERAGE_PARTIAL
    if changing and pushed_hint(repository, changing[0].sha, deadline):
        result.lines.append("the newest of those commits is on a remote-tracking branch (check it on the remote)")
    return result


def scanner_digest_from_tree(repository: GitRepository, tree_sha: str, deadline: Deadline) -> Optional[str]:
    """agent_tree_hashing.hash_directory_tree's digest for a folder as committed (None when not reproducible).

    Not reproducible: a submodule, an unreadable object, or the scanner's file cap reached (its
    truncation depends on the on-disk walk order).
    """
    entries = []  # type: List[str]
    stack = [("", tree_sha)]
    while stack:
        deadline.check()
        prefix, sha = stack.pop()
        try:
            tree_entries = repository.tree(sha)
        except GitReadError:
            return None
        for entry in tree_entries:
            relative = prefix + entry.name
            if entry.mode == TREE_MODE:
                if entry.name not in SKIPPED_TREE_NAMES:
                    stack.append((relative + "/", entry.sha))
                continue
            if entry.mode == GITLINK_MODE:
                return None
            if entry.name in SKIPPED_TREE_NAMES and entry.mode != SYMLINK_MODE:
                continue
            try:
                content = repository.blob(entry.sha)
            except GitReadError:
                return None
            if entry.mode == SYMLINK_MODE:
                entries.append("%s -> %s" % (relative, content.decode("utf-8", "surrogateescape")))
            elif len(content) > MAX_HASHED_FILE_BYTES:
                entries.append("%s oversize:%d" % (relative, len(content)))
            else:
                entries.append("%s %s" % (relative, hashlib.sha256(content).hexdigest()))
            if len(entries) >= MAX_FILES_PER_HASHED_TREE:
                return None
    return hashlib.sha256("\n".join(sorted(entries)).encode("utf-8")).hexdigest()


def disk_files(folder: Path, deadline: Deadline) -> Dict[str, Path]:
    """Regular files under a folder, keyed by relative path (symlinks and skipped names left out)."""
    files = {}  # type: Dict[str, Path]
    if local_kind(folder) != "dir":
        return files
    for directory, subdirectory_names, file_names, _links in walk_without_following(folder):
        deadline.check()
        subdirectory_names[:] = [name for name in subdirectory_names if name not in SKIPPED_TREE_NAMES]
        for name in file_names:
            if name in SKIPPED_TREE_NAMES:
                continue
            path = directory / name
            files[str(path.relative_to(folder))] = path
            if len(files) >= MAX_FOLDER_FILES:
                return files
    return files


def status_change_time(path: Path) -> Optional[float]:
    """The file's status-change time (ctime: a program cannot set it back), None when unreadable."""
    try:
        return os.lstat(str(path)).st_ctime
    except OSError:
        return None


def changed_files(folder: Path, window_start: float, window_end: float, deadline: Deadline) -> Tuple[Dict[str, Path], int]:
    """({relative: path} changed inside [start, end], count changed again after the end).

    A file rewritten after the scan shows only its newest change time, so its state at scan
    time cannot be reconstructed; it is counted apart and never treated as covered.
    """
    inside = {}  # type: Dict[str, Path]
    after = 0
    for relative, path in disk_files(folder, deadline).items():
        changed_at = status_change_time(path)
        if changed_at is None or changed_at < window_start:
            continue
        if changed_at > window_end:
            after += 1
        else:
            inside[relative] = path
    return inside, after


def folder_coverage(repository: GitRepository, history: WindowHistory, relative_folder: str, disk_folder: Path,
                    approved_digest: Optional[str], today_digest: Optional[str], window_start: float,
                    window_end: float, deadline: Deadline) -> CommitCoverage:
    """Commit coverage for a folder: exact digest match at both ends, else per-file counts."""
    every_change = commits_changing(repository, history, relative_folder)
    changing = [commit for commit in every_change if not is_automatic(commit)]
    head_tree = entry_id(repository, history.head, relative_folder)
    before_tree = entry_id(repository, before_commit(history, changing), relative_folder)
    head_digest = scanner_digest_from_tree(repository, head_tree, deadline) if head_tree else None
    before_digest = scanner_digest_from_tree(repository, before_tree, deadline) if before_tree else None
    by_commit = 0
    without_commit = 0
    inside, changed_after = changed_files(disk_folder, window_start, window_end, deadline)
    for relative, path in inside.items():
        disk_bytes = read_disk_bytes(path)
        head_id = tree_entry_id(repository, head_tree, relative)
        before_id = tree_entry_id(repository, before_tree, relative)
        if disk_bytes is not None and head_id is not None and git_blob_id(disk_bytes) == head_id and head_id != before_id:
            by_commit += 1
        elif disk_bytes is None or head_id is None or git_blob_id(disk_bytes) != head_id:
            without_commit += 1
    result = CommitCoverage(coverage=COVERAGE_NONE, commits=changing[:MAX_LISTED_COMMITS])
    exact_today = head_digest is not None and head_digest == today_digest
    exact_before = before_digest is not None and before_digest == approved_digest
    result.lines.append("%d of %d files changed in the window match commits; %d changed with no commit" % (
        by_commit, by_commit + without_commit, without_commit))
    if exact_today:
        result.lines.append("today's folder is exactly the committed folder at HEAD")
    if exact_before:
        result.lines.append("the approved folder is exactly the committed folder at the start of the window")
    if without_commit:
        result.gaps.append("%d file(s) changed with no commit" % without_commit)
    if changed_after:
        result.gaps.append("%d file(s) were rewritten after the scan, so their state at scan time is unknown" % changed_after)
    if not exact_today:
        result.gaps.append("today's folder could not be matched exactly to a commit")
    if not exact_before:
        result.gaps.append("the approved folder could not be matched exactly to a commit")
    if history.repository_is_new:
        result.gaps.append("the repository is new: not recorded before the window, or its history starts in it")
    if len(every_change) > len(changing):
        result.gaps.append("automatic backup commits changed this folder; those never count")
    if changing and exact_today and exact_before and not changed_after and not history.repository_is_new:
        result.coverage = COVERAGE_FULL
    elif changing or by_commit:
        result.coverage = COVERAGE_PARTIAL
    return result


def is_regular_file(path: Path) -> bool:
    """lstat says regular file (symlinks are not followed; never on a removable volume)."""
    return local_kind(path) == "file"
