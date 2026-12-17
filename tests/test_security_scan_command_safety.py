"""Security scan R1: no external command runs inside, or takes configuration from, an attacker-controlled place.

Reproduces the reviewer's repo whose `.git/config` sets `log.showSignature` and `gpg.program`:
`inspect` must not run git at all. Every command gets a fixed cwd (/) and a minimal fixed
environment; tools are found at fixed absolute paths, never through PATH; sqlite3 never reads ~/.sqliterc.
"""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import __main__ as cli  # noqa: E402
from security_scan import bounded_io, workspace_files  # noqa: E402
from security_scan.bounded_io import ALLOWED_ENVIRONMENT_KEYS, SAFE_COMMAND_CWD, run_command  # noqa: E402
from security_scan.collectors import privacy_grants, tailscale_state  # noqa: E402
from security_scan.model import FindingKind, SeverityHint, make_finding  # noqa: E402
from security_scan.workspace_files import WorkspacePaths, write_json_atomically  # noqa: E402

TODAY = "2026-01-02"


def make_evil_repo(tmp_path):
    """A committed repo whose config makes `git log` run an attacker program."""
    repo = tmp_path / "evilrepo"
    repo.mkdir()
    (repo / "file.txt").write_text("x\n")
    marker = tmp_path / "PWNED.txt"
    program = tmp_path / "evil-gpg.sh"
    program.write_text("#!/bin/bash\necho ran >> %s\nexit 1\n" % marker)
    program.chmod(0o755)
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    for argv in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "c"]):
        subprocess.run(["/usr/bin/git", "-C", str(repo)] + argv, check=True, env=env, capture_output=True)
    with open(repo / ".git" / "config", "a") as handle:
        handle.write("[log]\n\tshowSignature = true\n[gpg]\n\tprogram = %s\n" % program)
    return repo, marker


def test_inspect_never_runs_git_in_an_attacker_repo(tmp_path, monkeypatch, capsys):
    repo, marker = make_evil_repo(tmp_path)
    monkeypatch.setattr(cli, "today_text", lambda: TODAY)
    monkeypatch.setenv("MINERU_HOME", str(tmp_path / "ws"))
    paths = WorkspacePaths.for_home(tmp_path / "ws")
    finding = make_finding(FindingKind.ADDED, "agent_configuration", "script|%s" % (repo / "file.txt"), SeverityHint.HIGH,
                           "s", {"info": {"path": str(repo / "file.txt")}})
    finding.update({"first_seen": TODAY, "status": "new"})
    write_json_atomically(paths.raw_path(TODAY, "json"), {"date": TODAY, "findings": [finding], "collector_errors": []})
    assert cli.main(["inspect", finding["id"]]) == 0
    output = capsys.readouterr().out
    assert not marker.exists()
    assert "last commits" not in output and "git log" not in output and "created" in output


def test_commands_run_from_root_with_a_minimal_environment(monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/attacker")
    monkeypatch.setenv("DYLD_INSERT_LIBRARIES", "/attacker/x.dylib")
    environment = run_command(["/usr/bin/env"]).stdout.splitlines()
    keys = {line.split("=", 1)[0] for line in environment if "=" in line}
    assert keys <= set(ALLOWED_ENVIRONMENT_KEYS) and "PATH" in keys
    assert run_command(["/bin/pwd"]).stdout.strip() == SAFE_COMMAND_CWD == "/"


def test_every_direct_subprocess_uses_the_safe_cwd_and_environment(tmp_path, monkeypatch):
    calls = []

    def spy(argv, deadline, env=None, cwd=None, stdin_text=None):
        calls.append((argv[0], cwd, env))
        return bounded_io.CommandOutcome(argv=argv, status="ok", returncode=0, stdout="")

    monkeypatch.setattr(bounded_io, "run_with_deadline", spy)
    monkeypatch.setattr(workspace_files, "run_with_deadline", spy)
    (tmp_path / "f").write_text("x")
    bounded_io.read_text_bounded(tmp_path / "f")
    workspace_files.trash_with_cli([tmp_path / "f"])
    run_command(["/usr/bin/true"])
    assert calls and all(cwd == "/" and env is not None and set(env) <= set(ALLOWED_ENVIRONMENT_KEYS)
                         for _argv0, cwd, env in calls)


def test_tools_are_never_found_through_path(tmp_path, monkeypatch):
    fake = tmp_path / "tailscale"
    fake.write_text("#!/bin/bash\necho owned\n")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    assert tailscale_state.find_tailscale_binary() != str(fake)


def test_sqlite3_never_reads_a_startup_file():
    argv = privacy_grants.sqlite_argv(Path("/nonexistent.db"))
    assert argv[:3] == ["/usr/bin/sqlite3", "-init", "/dev/null"]


def test_environment_sets_a_fixed_term_so_tailscale_runs_as_a_cli():
    # The macOS app-bundled tailscale binary starts its GUI instead of the CLI when TERM is unset (as under launchd).
    environment = bounded_io.command_environment()
    assert environment.get("TERM") == "dumb" and "TERM" in ALLOWED_ENVIRONMENT_KEYS
