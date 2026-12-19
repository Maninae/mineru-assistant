"""Shared fixtures for the intent-evidence tests: synthetic git repositories and transcript lines.

Only the TESTS run git (to build repositories); the code under test never does.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Dict, Optional

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def git(repository: Path, *arguments: str, when: Optional[int] = None) -> str:
    """Run git in a test repository with a fixed identity (and optional fixed author/committer time)."""
    environment = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", HOME=str(repository.parent),
                       GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
                       GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
    if when is not None:
        environment["GIT_AUTHOR_DATE"] = environment["GIT_COMMITTER_DATE"] = "@%d +0000" % when
    return subprocess.run(["git", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false", *arguments],
                          cwd=str(repository), env=environment, check=True, capture_output=True,
                          text=True).stdout.strip()


def make_repository(path: Path) -> Path:
    """An empty repository with a working tree at `path`."""
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    return path


def registry_for(*repositories: Path) -> Dict[str, Dict[str, str]]:
    """A repository registry in which these repositories (with their current `.git`) were recorded long ago."""
    registry = {}  # type: Dict[str, Dict[str, str]]
    for repository in repositories:
        status = os.lstat(str(Path(repository) / ".git"))
        registry[os.path.realpath(str(repository))] = {"first_seen": "2000-01-01",
                                                       "git_id": "%d:%d" % (status.st_dev, status.st_ino)}
    return registry


def commit_file(repository: Path, relative: str, content: str, message: str, when: int) -> str:
    """Write a file, commit it at a fixed time, return the commit id."""
    target = repository / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    git(repository, "add", relative)
    git(repository, "commit", "-q", "-m", message, when=when)
    return git(repository, "rev-parse", "HEAD")


def telegram_entry(text: str, timestamp: str, stamp: str = "[2026-12-17 18:06 PST]\n", **overrides) -> Dict:
    """A transcript line shaped like a daemon-relayed owner message."""
    entry = {"type": "user", "isSidechain": False, "userType": "external", "entrypoint": "sdk-cli",
             "promptSource": "sdk", "turnOrigin": "sdk", "timestamp": timestamp,
             "message": {"role": "user", "content": stamp + text}}
    entry.update(overrides)
    return entry


def terminal_entry(text: str, timestamp: str, **overrides) -> Dict:
    """A transcript line shaped like a message typed in a terminal session."""
    entry = {"type": "user", "isSidechain": False, "userType": "external", "entrypoint": "cli",
             "promptSource": "typed", "turnOrigin": "human", "timestamp": timestamp,
             "message": {"role": "user", "content": text}}
    entry.update(overrides)
    return entry


def write_transcript(projects: Path, name: str, entries) -> Path:
    """`<projects>/<project>/<name>.jsonl` with one compact JSON entry per line (as Claude Code writes them)."""
    folder = projects / "-example-project"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name + ".jsonl")
    path.write_text("".join(json.dumps(entry, separators=(",", ":")) + "\n" for entry in entries))
    return path
