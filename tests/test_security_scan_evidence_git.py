"""Commit-history evidence: the git reader matches git itself (loose and packed), and the coverage rules hold."""

import hashlib
import subprocess
import zlib

import pytest

from security_scan_evidence_fixtures import commit_file, git, make_repository  # noqa: E402

from security_scan.agent_tree_hashing import hash_directory_tree
from security_scan.evidence_git_history import (
    COVERAGE_FULL,
    COVERAGE_NONE,
    COVERAGE_PARTIAL,
    Deadline,
    file_coverage,
    find_repository,
    folder_coverage,
    scanner_digest_from_tree,
    window_history,
)
from security_scan.evidence_git_objects import GitReadError, GitRepository, apply_delta, git_blob_id

T0 = 1797500000  # a fixed epoch in Dec 2026


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@pytest.mark.parametrize("packed", [False, True])
def test_reader_agrees_with_git_loose_and_packed(tmp_path, packed):
    repository = make_repository(tmp_path / "repo")
    big = "".join("line %d of a file that deltas well\n" % index for index in range(4000))
    commit_file(repository, "app/big.txt", big, "first", T0)
    commit_file(repository, "app/big.txt", big.replace("line 7 ", "LINE 7 "), "second: tweak", T0 + 60)
    if packed:
        git(repository, "gc", "-q", "--aggressive")
        assert list((repository / ".git" / "objects" / "pack").glob("*.pack"))
    reader = GitRepository.at(repository)
    head = reader.resolve_ref("HEAD")
    assert head == git(repository, "rev-parse", "HEAD")
    commit = reader.commit(head)
    assert commit.subject == "second: tweak" and commit.committer_time == T0 + 60
    entry = reader.entry_at(commit.tree, "app/big.txt")
    assert entry.sha == git(repository, "rev-parse", "HEAD:app/big.txt")
    assert reader.blob(entry.sha) == (repository / "app" / "big.txt").read_bytes()
    parent_blob = reader.entry_at(reader.commit(commit.parents[0]).tree, "app/big.txt").sha
    assert reader.blob(parent_blob).decode() == big


def test_corrupt_or_hostile_objects_raise_instead_of_hanging(tmp_path):
    repository = make_repository(tmp_path / "repo")
    commit_file(repository, "f.txt", "x\n", "c", T0)
    reader = GitRepository.at(repository)
    blob_id = git(repository, "rev-parse", "HEAD:f.txt")
    loose = repository / ".git" / "objects" / blob_id[:2] / blob_id[2:]
    loose.chmod(0o644)
    loose.write_bytes(zlib.compress(b"blob 2\0y\n"))  # right size, wrong content -> id mismatch
    with pytest.raises(GitReadError):
        reader.read_object(blob_id)
    with pytest.raises(GitReadError):
        apply_delta(b"abc", bytes([3, 200, 1, 0x90, 0x00]))  # target size over nothing / copy past base
    with pytest.raises(GitReadError):
        reader.read_object("not-an-id")


def test_symlinked_dot_git_is_refused(tmp_path):
    real = make_repository(tmp_path / "real")
    planted = tmp_path / "planted"
    planted.mkdir()
    (planted / ".git").symlink_to(real / ".git")
    with pytest.raises(GitReadError):
        GitRepository.at(planted)


def test_full_coverage_when_bytes_commit_and_before_state_all_match(tmp_path):
    repository = make_repository(tmp_path / "repo")
    commit_file(repository, "app/server.py", "old\n", "base", T0)
    window_start = T0 + 100
    git(repository, "commit", "-q", "--allow-empty", "-m", "marker", when=T0 + 50)
    commit_file(repository, "app/server.py", "new\n", "feature", T0 + 200)
    reader = GitRepository.at(repository)
    history = window_history(reader, window_start, Deadline(30), True)
    coverage = file_coverage(reader, history, "app/server.py", repository / "app" / "server.py",
                             sha256_text("old\n"), Deadline(30))
    assert coverage.coverage == COVERAGE_FULL
    assert [commit.subject for commit in coverage.commits] == ["feature"]


def test_uncommitted_edit_is_partial_and_says_so(tmp_path):
    repository = make_repository(tmp_path / "repo")
    commit_file(repository, "s.sh", "old\n", "base", T0)
    commit_file(repository, "s.sh", "new\n", "change", T0 + 200)
    (repository / "s.sh").write_text("new plus a planted line\n")
    reader = GitRepository.at(repository)
    coverage = file_coverage(reader, window_history(reader, T0 + 100, Deadline(30), True), "s.sh", repository / "s.sh",
                             sha256_text("old\n"), Deadline(30))
    assert coverage.coverage == COVERAGE_PARTIAL
    assert any("differs from every commit" in gap for gap in coverage.gaps)


def test_no_commit_in_window_is_none(tmp_path):
    repository = make_repository(tmp_path / "repo")
    commit_file(repository, "s.sh", "only\n", "base", T0)
    (repository / "s.sh").write_text("edited by something\n")
    reader = GitRepository.at(repository)
    coverage = file_coverage(reader, window_history(reader, T0 + 100, Deadline(30), True), "s.sh", repository / "s.sh",
                             sha256_text("only\n"), Deadline(30))
    assert coverage.coverage == COVERAGE_NONE


def test_approved_bytes_not_at_window_start_is_only_partial(tmp_path):
    repository = make_repository(tmp_path / "repo")
    commit_file(repository, "s.sh", "committed-old\n", "base", T0)
    commit_file(repository, "s.sh", "new\n", "change", T0 + 200)
    reader = GitRepository.at(repository)
    coverage = file_coverage(reader, window_history(reader, T0 + 100, Deadline(30), True), "s.sh", repository / "s.sh",
                             sha256_text("an uncommitted approved version\n"), Deadline(30))
    assert coverage.coverage == COVERAGE_PARTIAL


def test_back_dated_commit_still_counts_when_the_reflog_puts_it_in_the_window(tmp_path):
    """Commit times are author-controlled: a commit dated long ago that ARRIVED in the window counts.

    This is the documented forgery: the output's commit caveat says times can be back-dated.
    """
    repository = make_repository(tmp_path / "repo")
    commit_file(repository, "s.sh", "old\n", "base", T0)
    reader = GitRepository.at(repository)
    entries = reader.reflog()
    assert entries
    commit_file(repository, "s.sh", "new\n", "back-dated", T0 - 10 * 86400)
    log_path = repository / ".git" / "logs" / "HEAD"
    lines = log_path.read_text().splitlines()
    # Re-stamp the reflog lines: the base arrived before the window, the back-dated commit inside it.
    restamped = [lines[0].replace(lines[0].split("\t")[0].split(" ")[-2], str(T0 + 10)),
                 lines[1].replace(lines[1].split("\t")[0].split(" ")[-2], str(T0 + 500))]
    log_path.write_text("\n".join(restamped) + "\n")
    history = window_history(GitRepository.at(repository), T0 + 100, Deadline(30), True)
    assert history.basis == "reflog"
    assert [commit.subject for commit in history.new_commits] == ["back-dated"]


def test_without_reflog_the_window_falls_back_to_commit_time(tmp_path):
    repository = make_repository(tmp_path / "repo")
    commit_file(repository, "s.sh", "old\n", "base", T0)
    commit_file(repository, "s.sh", "new\n", "late", T0 + 500)
    (repository / ".git" / "logs" / "HEAD").unlink()
    history = window_history(GitRepository.at(repository), T0 + 100, Deadline(30), True)
    assert history.basis == "commit time"
    assert [commit.subject for commit in history.new_commits] == ["late"]


def test_window_edge_commit_exactly_at_start_counts_and_one_second_before_does_not(tmp_path):
    repository = make_repository(tmp_path / "repo")
    commit_file(repository, "a", "1\n", "before", T0 + 99)
    commit_file(repository, "a", "2\n", "at start", T0 + 100)
    (repository / ".git" / "logs" / "HEAD").unlink()
    history = window_history(GitRepository.at(repository), T0 + 100, Deadline(30), True)
    assert [commit.subject for commit in history.new_commits] == ["at start"]


def test_scanner_tree_digest_from_git_equals_the_scanners_own_hash(tmp_path):
    repository = make_repository(tmp_path / "repo")
    skill = repository / "skills" / "example"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("# skill\n")
    (skill / "scripts" / "run.py").write_text("print(1)\n")
    (skill / "link").symlink_to("SKILL.md")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "skill", when=T0)
    reader = GitRepository.at(repository)
    subtree = reader.entry_at(reader.commit(reader.resolve_ref("HEAD")).tree, "skills/example").sha
    assert scanner_digest_from_tree(reader, subtree, Deadline(30)) == hash_directory_tree(skill)[0]


def test_folder_many_files_collapse_to_counts(tmp_path):
    repository = make_repository(tmp_path / "repo")
    skill = repository / "skills" / "example"
    skill.mkdir(parents=True)
    for index in range(5):
        (skill / ("f%d.md" % index)).write_text("v1 %d\n" % index)
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "v1", when=T0)
    approved = hash_directory_tree(skill)[0]
    reader_start = T0 + 100
    import time as time_module
    window_start = time_module.time() - 5
    for index in range(3):
        (skill / ("f%d.md" % index)).write_text("v2 %d\n" % index)
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "v2", when=T0 + 200)
    (skill / "f4.md").write_text("edited without a commit\n")
    reader = GitRepository.at(repository)
    history = window_history(reader, reader_start, Deadline(30), True)
    coverage = folder_coverage(reader, history, "skills/example", skill, approved, hash_directory_tree(skill)[0],
                               window_start, time_module.time() + 5, Deadline(30))
    assert coverage.coverage == COVERAGE_PARTIAL
    assert "3 of 4 files changed in the window match commits; 1 changed with no commit" in coverage.lines


def test_folder_fully_covered_when_both_digests_match_commits(tmp_path):
    repository = make_repository(tmp_path / "repo")
    skill = repository / "skills" / "example"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("v1\n")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "v1", when=T0)
    approved = hash_directory_tree(skill)[0]
    import time as time_module
    window_start = time_module.time() - 5
    (skill / "SKILL.md").write_text("v2\n")
    git(repository, "add", "-A")
    git(repository, "commit", "-q", "-m", "v2", when=T0 + 200)
    reader = GitRepository.at(repository)
    coverage = folder_coverage(reader, window_history(reader, T0 + 100, Deadline(30), True), "skills/example", skill,
                               approved, hash_directory_tree(skill)[0], window_start, time_module.time() + 5,
                               Deadline(30))
    assert coverage.coverage == COVERAGE_FULL


def test_repository_outside_the_allowed_roots_is_never_consulted(tmp_path):
    allowed = tmp_path / "Developer"
    inside = make_repository(allowed / "tool")
    commit_file(inside, "x.sh", "a\n", "c", T0)
    outside = make_repository(tmp_path / "Library" / "LaunchAgents")
    commit_file(outside, "evil.plist", "x\n", "planted", T0)
    assert find_repository(inside / "x.sh", [allowed]) is not None
    assert find_repository(outside / "evil.plist", [allowed]) is None


def test_evidence_code_never_runs_a_process(tmp_path, monkeypatch):
    repository = make_repository(tmp_path / "repo")
    commit_file(repository, "s.sh", "old\n", "base", T0)
    commit_file(repository, "s.sh", "new\n", "change", T0 + 200)

    def refuse(*_arguments, **_keywords):
        raise AssertionError("the evidence step must not start a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    reader = GitRepository.at(repository)
    coverage = file_coverage(reader, window_history(reader, T0 + 100, Deadline(30), True), "s.sh", repository / "s.sh",
                             sha256_text("old\n"), Deadline(30))
    assert coverage.coverage == COVERAGE_FULL


def test_blob_id_matches_git_hash_object(tmp_path):
    sample = tmp_path / "f"
    sample.write_bytes(b"hello\n")
    assert git_blob_id(sample.read_bytes()) == subprocess.run(
        ["git", "hash-object", str(sample)], capture_output=True, text=True, check=True).stdout.strip()


def test_deadline_stops_a_long_walk(tmp_path):
    repository = make_repository(tmp_path / "repo")
    for index in range(5):
        commit_file(repository, "a", "%d\n" % index, "c%d" % index, T0 + index)
    deadline = Deadline(0)
    with pytest.raises(TimeoutError):
        window_history(GitRepository.at(repository), T0 - 1, deadline)
