"""Recovery doctor: WIP snapshot refs on scratch repositories, and the git health check."""

import datetime as dt
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from recovery_doctor import git_worktrees, wip_snapshot  # noqa: E402
from recovery_doctor.settings import Settings  # noqa: E402

START = dt.datetime(2026, 3, 11, 9, 0, tzinfo=dt.timezone.utc)
ENV = dict({k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")


def git(repo, *arguments):
    return subprocess.run(["git", "-C", str(repo), *arguments], check=True, capture_output=True, text=True, env=ENV).stdout


def make_repo(path):
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", "main")
    (path / "kept.txt").write_text("one\n")
    (path / "removed.txt").write_text("bye\n")
    (path / ".gitignore").write_text("*.secret\n")
    git(path, "add", "-A")
    git(path, "commit", "-qm", "first")
    return path


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "roots" / "repo")


def snap(repo, minutes=0):
    return wip_snapshot.snapshot_worktree(str(repo), START + dt.timedelta(minutes=minutes))


def dirty(repo):
    (repo / "kept.txt").write_text("two\n")
    (repo / "staged.txt").write_text("staged\n")
    git(repo, "add", "staged.txt")
    (repo / "new file é.txt").write_text("untracked\n")
    (repo / "x.secret").write_text("token")
    os.replace(repo / "removed.txt", repo.parent.parent / "removed.txt")


def test_snapshot_holds_everything_and_touches_nothing(repo):
    dirty(repo)
    before = (git(repo, "status", "--porcelain"), git(repo, "rev-parse", "HEAD"), git(repo, "branch", "-a"))
    index_before = (repo / ".git" / "index").read_bytes()
    result = snap(repo)
    assert result.ref == "refs/wip/main/20260311T090000Z"
    assert (repo / ".git" / "index").read_bytes() == index_before
    names = git(repo, "-c", "core.quotepath=false", "ls-tree", "--name-only", result.ref).split("\n")
    assert set(filter(None, names)) == {".gitignore", "kept.txt", "staged.txt", "new file é.txt"}
    assert git(repo, "show", result.ref + ":kept.txt") == "two\n"
    assert git(repo, "rev-parse", result.ref + "^") == git(repo, "rev-parse", "HEAD")
    assert before == (git(repo, "status", "--porcelain"), git(repo, "rev-parse", "HEAD"), git(repo, "branch", "-a"))


def test_clean_and_unchanged_worktrees_write_no_ref(repo):
    assert snap(repo).note == wip_snapshot.CLEAN
    dirty(repo)
    assert snap(repo).ref
    assert snap(repo, 10).note == wip_snapshot.UNCHANGED
    (repo / "kept.txt").write_text("three\n")
    assert snap(repo, 20).ref


def test_only_the_newest_twelve_of_this_branch_are_kept(repo):
    git(repo, "update-ref", "refs/wip/main/sub/20200101T000000Z", "HEAD")  # branch `main/sub`, not ours
    for number in range(15):
        (repo / "kept.txt").write_text("v%d\n" % number)
        assert snap(repo, number).ref
    own = git_worktrees.snapshot_refs(str(repo), "main")
    assert len(own) == 12 and own[0].endswith("091400Z") and own[-1].endswith("090300Z")
    assert "refs/wip/main/sub/20200101T000000Z" in git(repo, "for-each-ref", "--format=%(refname)")


def test_big_files_are_left_out_and_too_much_data_skips(repo, monkeypatch):
    monkeypatch.setattr(wip_snapshot, "WIP_MAX_FILE_BYTES", 100)
    (repo / "big.bin").write_bytes(b"x" * 101)
    (repo / "small.txt").write_text("s")
    result = snap(repo)
    assert result.left_out == 1 and "big.bin" not in git(repo, "ls-tree", "--name-only", result.ref)
    monkeypatch.setattr(wip_snapshot, "WIP_MAX_FILE_BYTES", 10_000)
    monkeypatch.setattr(wip_snapshot, "WIP_MAX_TOTAL_BYTES", 50)
    assert snap(repo, 10).note.startswith("skipped")


def test_merge_conflict_detached_head_and_unborn_branch(repo, tmp_path):
    git(repo, "checkout", "-qb", "side")
    (repo / "kept.txt").write_text("side\n")
    git(repo, "commit", "-qam", "side")
    git(repo, "checkout", "-q", "main")
    (repo / "kept.txt").write_text("main\n")
    git(repo, "commit", "-qam", "main")
    subprocess.run(["git", "-C", str(repo), "merge", "side"], capture_output=True, env=ENV)
    conflict = snap(repo)
    assert "<<<<<<<" in git(repo, "show", conflict.ref + ":kept.txt")
    assert "UU kept.txt" in git(repo, "status", "--porcelain")  # the conflict itself is untouched
    git(repo, "merge", "--abort")
    git(repo, "checkout", "-q", "--detach")
    (repo / "kept.txt").write_text("detached\n")
    assert snap(repo).ref.startswith("refs/wip/detached-repo/")
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    git(unborn, "init", "-q", "-b", "main")
    (unborn / "a").write_text("a")
    assert snap(unborn).ref


def test_linked_worktrees_nested_repos_and_hooks(repo, tmp_path):
    hook = repo / ".git" / "hooks" / "post-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ntouch %s/hook-ran\n" % tmp_path)
    hook.chmod(0o755)
    linked = tmp_path / "elsewhere" / "linked"
    git(repo, "worktree", "add", "-q", "-b", "feature/x", str(linked))
    (linked / "w.txt").write_text("w")
    make_repo(linked / "nested")
    os.symlink(str(repo), str(repo.parent / "alias"))
    found = git_worktrees.discover_worktrees([repo.parent])
    assert [os.path.realpath(path) for path in found] == [os.path.realpath(repo), os.path.realpath(linked)]
    settings = Settings(home=tmp_path, worktree_roots=(repo.parent,))
    results = wip_snapshot.snapshot_all(settings, dry_run=False)
    assert [result.ref.rsplit("/", 1)[0] for result in results if result.ref] == ["refs/wip/feature/x"]
    assert not (tmp_path / "hook-ran").exists()
    tree = git_worktrees.dirty_worktrees(found)[0]
    assert tree.branch == "feature/x" and tree.newest_snapshot.startswith("refs/wip/feature/x/")


def test_dry_run_writes_no_ref(repo, tmp_path):
    dirty(repo)
    results = wip_snapshot.snapshot_all(Settings(home=tmp_path, worktree_roots=(repo.parent,)), dry_run=True)
    assert [result.note for result in results] == ["would snapshot"]
    assert git(repo, "for-each-ref", "refs/wip/") == ""


def test_git_health_names_the_damaged_repository_only(repo, tmp_path):
    healthy = make_repo(tmp_path / "roots" / "healthy")
    assert git_worktrees.damaged_repositories([str(repo), str(healthy)]) == []
    blob = git(repo, "rev-parse", "HEAD").strip()
    path = repo / ".git" / "objects" / blob[:2] / blob[2:]
    path.chmod(0o644)
    path.write_bytes(b"")  # what a power cut can leave behind
    problems = git_worktrees.damaged_repositories([str(repo), str(healthy)])
    assert len(problems) == 1 and problems[0].startswith(str(repo))
    assert git_worktrees.damaged_repositories([str(repo)], clock=iter([0, 999]).__next__) == [
        "1 repositories not checked (time limit)"]


def test_secret_looking_files_are_never_stored(repo):
    for name in (".env", ".env.local", "server.pem", "id_ed25519", "client_secret_1.json", "credentials.json"):
        (repo / name).write_text("s3cret")
    (repo / ".env.example").write_text("KEY=")
    result = snap(repo)
    names = set(git(repo, "ls-tree", "--name-only", result.ref).split())
    assert ".env.example" in names and result.left_out == 6
    assert not names & {".env", ".env.local", "server.pem", "id_ed25519", "client_secret_1.json", "credentials.json"}


def test_large_rewrites_are_stored_hourly_and_a_full_disk_stops_snapshots(repo, monkeypatch):
    monkeypatch.setattr(wip_snapshot, "WIP_LARGE_BYTES", 1000)

    def rewrite(minutes):
        when = (START + dt.timedelta(minutes=minutes)).timestamp()
        (repo / "render.bin").write_bytes(os.urandom(2000))
        os.utime(repo / "render.bin", (when, when))
        return snap(repo, minutes)
    assert rewrite(0).ref
    assert "hourly" in rewrite(10).note
    (repo / "kept.txt").write_text("small\n")
    os.utime(repo / "kept.txt", (START.timestamp() + 1200,) * 2)
    os.utime(repo / "render.bin", (START.timestamp() - 60,) * 2)
    assert snap(repo, 21).ref          # the big file did not change since the last snapshot
    assert rewrite(90).ref
    monkeypatch.setattr(wip_snapshot, "free_bytes", lambda path: 10)
    (repo / "kept.txt").write_text("again\n")
    assert "disk" in snap(repo, 200).note
