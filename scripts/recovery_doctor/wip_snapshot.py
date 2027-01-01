"""WIP snapshot refs: every dirty worktree's state as a commit under refs/wip/<branch>/<UTC time>.

Python 3.9 compatible. Bounds what a power cut can lose to one interval.

- Never touches the working tree, the real index, HEAD, or a branch: it copies the index, stages
  into the copy (GIT_INDEX_FILE), then write-tree, commit-tree, update-ref.
- Untracked files are included, .gitignore is honored. Files over WIP_MAX_FILE_BYTES are left
  out, and a worktree with more than WIP_MAX_TOTAL_BYTES to store is skipped (named in the log).
- Files named like secrets are left out (a stored copy would outlive the file).
- Disk use is bounded: more than WIP_LARGE_BYTES of new data is stored hourly, and nothing is
  stored when less than WIP_MIN_FREE_BYTES is free.
- No new ref when the tree equals the newest snapshot or HEAD. The newest WIP_REFS_KEPT stay.
- refs/wip/ is local: `git push` and `git push --all` ignore it. `git push --mirror` would not.
- Objects and refs are fsynced (git's default skips loose objects), since a power cut is the point.
- Restore: `git diff HEAD <ref>`, `git restore --source=<ref> -- <path>`.
"""

import datetime as dt
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from recovery_doctor.git_worktrees import (
    WIP_REF_PREFIX, branch_slug, discover_worktrees, git, newest_snapshot_ref, snapshot_refs,
)
from recovery_doctor.settings import (
    WIP_LARGE_BYTES, WIP_LARGE_INTERVAL_SECONDS, WIP_MAX_FILE_BYTES, WIP_MAX_TOTAL_BYTES, WIP_MIN_FREE_BYTES,
    WIP_REFS_KEPT, WIP_SECRET_NAME, Settings,
)

logger = logging.getLogger("recovery_doctor")

SNAPSHOT_IDENTITY = {
    "GIT_AUTHOR_NAME": "wip-snapshot", "GIT_AUTHOR_EMAIL": "wip-snapshot@localhost",
    "GIT_COMMITTER_NAME": "wip-snapshot", "GIT_COMMITTER_EMAIL": "wip-snapshot@localhost",
}
DURABLE = ["-c", "core.fsync=loose-object,reference", "-c", "core.fsyncMethod=fsync"]
CLEAN = "clean"
UNCHANGED = "unchanged since the last snapshot"
REF_TIME_FORMAT = "%Y%m%dT%H%M%SZ"


class SnapshotFailed(Exception):
    """A git step failed; the worktree and its index are untouched."""


@dataclass
class SnapshotResult:
    """One worktree: the new ref, or why there is none."""

    worktree: str
    ref: str = ""
    note: str = ""
    left_out: int = 0


def checked(worktree: str, arguments: List[str], index_file: str, stdin_text: Optional[str] = None) -> str:
    """Run git against the temporary index; raise on any failure."""
    extra = dict(SNAPSHOT_IDENTITY, GIT_INDEX_FILE=index_file)
    outcome = git(worktree, arguments, extra_env=extra, stdin_text=stdin_text)
    if not outcome.succeeded:
        raise SnapshotFailed("%s: %s" % (arguments[0], (outcome.stderr.strip() or outcome.status)[:200]))
    return outcome.stdout


def paths_to_stage(worktree: str, index_file: str) -> List[str]:
    """Modified, deleted, and untracked-but-not-ignored paths relative to the worktree root."""
    listing = checked(worktree, ["ls-files", "-z", "--modified", "--deleted", "--others", "--exclude-standard"], index_file)
    return [path for path in dict.fromkeys(listing.split("\0")) if path and not path.endswith("/")]


def free_bytes(path: str) -> int:
    """Free space on the volume holding `path`."""
    return shutil.disk_usage(path).free


def snapshot_ts(ref: str) -> float:
    """When a snapshot ref was written (0.0 for none or an unreadable name)."""
    try:
        when = dt.datetime.strptime(ref.rsplit("/", 1)[-1], REF_TIME_FORMAT)
    except ValueError:
        return 0.0
    return when.replace(tzinfo=dt.timezone.utc).timestamp()


def paths_to_store(worktree: str, paths: List[str], last_ts: float, now_ts: float) -> List[str]:
    """Paths fit to store; raises when together they are too much, or too much for so soon."""
    kept, total, fresh = [], 0, 0  # type: List[str], int, int
    for path in paths:
        full = os.path.join(worktree, path)
        if os.path.isdir(full) and not os.path.islink(full):
            continue  # a submodule or nested repository
        if WIP_SECRET_NAME.match(os.path.basename(path)):
            continue
        try:
            facts = os.lstat(full)
            size, changed_ts = facts.st_size, facts.st_mtime
        except OSError:
            size, changed_ts = 0, 0.0  # deleted: staging records the removal
        if size > WIP_MAX_FILE_BYTES:
            continue
        kept.append(path)
        total += size
        fresh += size if changed_ts > last_ts else 0
    if total > WIP_MAX_TOTAL_BYTES:
        raise SnapshotFailed("more than %d MB of changes" % (WIP_MAX_TOTAL_BYTES // 1_000_000))
    if fresh > WIP_LARGE_BYTES and 0 <= now_ts - last_ts < WIP_LARGE_INTERVAL_SECONDS:
        raise SnapshotFailed("large changes are stored hourly")
    return kept


def snapshot_worktree(path: str, now: dt.datetime) -> SnapshotResult:
    """Write one snapshot ref if the worktree changed since the last one."""
    status = git(path, ["status", "--porcelain"])
    if not status.succeeded:
        return SnapshotResult(path, note="git status failed")
    if not status.stdout.strip():
        return SnapshotResult(path, note=CLEAN)
    worktree = git(path, ["rev-parse", "--show-toplevel"]).stdout.strip() or path
    if free_bytes(worktree) < WIP_MIN_FREE_BYTES:
        return SnapshotResult(path, note="skipped: the disk is nearly full")
    last_ts = snapshot_ts(newest_snapshot_ref(worktree, branch_slug(worktree)))
    scratch = tempfile.mkdtemp(prefix="wip-index-")
    try:
        index_file = os.path.join(scratch, "index")
        real_index = git(worktree, ["rev-parse", "--path-format=absolute", "--git-path", "index"]).stdout.strip()
        if real_index and os.path.exists(real_index):
            shutil.copyfile(real_index, index_file)
        changed = paths_to_stage(worktree, index_file)
        stored = paths_to_store(worktree, changed, last_ts, now.timestamp())
        if stored:
            checked(worktree, DURABLE + ["update-index", "--add", "--remove", "-z", "--stdin"], index_file,
                    stdin_text="\0".join(stored) + "\0")
        tree = checked(worktree, DURABLE + ["write-tree"], index_file).strip()
        return commit_snapshot(worktree, tree, index_file, now, len(changed) - len(stored))
    except SnapshotFailed as failure:
        return SnapshotResult(path, note="skipped: %s" % failure)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)  # our own temporary index only


def commit_snapshot(worktree: str, tree: str, index_file: str, now: dt.datetime, left_out: int) -> SnapshotResult:
    """Commit the tree on top of HEAD and point a new ref at it, unless nothing changed."""
    slug = branch_slug(worktree)
    newest = newest_snapshot_ref(worktree, slug)
    head = git(worktree, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"]).stdout.strip()
    for known in (newest, head):
        if known and git(worktree, ["rev-parse", "--verify", "--quiet", known + "^{tree}"]).stdout.strip() == tree:
            return SnapshotResult(worktree, note=UNCHANGED if known == newest else CLEAN, left_out=left_out)
    parent = ["-p", head] if head else []
    message = "WIP snapshot of %s" % slug
    commit = checked(worktree, DURABLE + ["commit-tree", tree] + parent + ["-m", message], index_file).strip()
    ref = "%s%s/%s" % (WIP_REF_PREFIX, slug, now.strftime(REF_TIME_FORMAT))
    checked(worktree, DURABLE + ["update-ref", ref, commit], index_file)
    prune_snapshots(worktree, slug)
    return SnapshotResult(worktree, ref=ref, left_out=left_out)


def prune_snapshots(worktree: str, slug: str) -> None:
    """Drop this branch's snapshots beyond the newest WIP_REFS_KEPT."""
    for ref in snapshot_refs(worktree, slug)[WIP_REFS_KEPT:]:
        git(worktree, ["update-ref", "-d", ref])


def snapshot_all(settings: Settings, dry_run: bool) -> List[SnapshotResult]:
    """Every dirty worktree under the configured roots; one failure never stops the rest."""
    now = dt.datetime.now(dt.timezone.utc)
    results = []  # type: List[SnapshotResult]
    for path in discover_worktrees([Path(root) for root in settings.worktree_roots]):
        try:
            if dry_run:
                dirty = bool(git(path, ["status", "--porcelain"]).stdout.strip())
                results.append(SnapshotResult(path, note="would snapshot" if dirty else CLEAN))
            else:
                results.append(snapshot_worktree(path, now))
        except Exception as error:  # noqa: BLE001 - one odd repository must not stop the others
            results.append(SnapshotResult(path, note="skipped: %s" % type(error).__name__))
    for result in results:
        if result.note != CLEAN:
            logger.info("wip %s: %s", result.worktree, result.ref or result.note)
    return results
