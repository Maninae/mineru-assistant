"""run_cc_job's optional restricted invocation (CC_JOB_ARGS_FILE, CC_JOB_WORKDIR) leaves every other job unchanged.

The real bash library runs in a child /bin/bash with a stub CC_BIN that records its argv
and working directory. Without the two variables the command line must be byte-for-byte
the legacy one; with them, the file's arguments replace `--permission-mode bypassPermissions`
and the CLI runs in the given folder. Every other trigger is also run end to end (where it
has no pre-steps) or checked never to set the variables.
"""

import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
LIB = SCRIPTS / "cc-job-lib.sh"
LEGACY_PREFIX = ["--permission-mode", "bypassPermissions", "--model"]


def make_stub(tmp_path):
    """A CC_BIN stub that writes its cwd and one argv entry per line."""
    record = tmp_path / "argv.txt"
    stub = tmp_path / "cc-stub.sh"
    stub.write_text("#!/bin/bash\n{ pwd; for a in \"$@\"; do echo \"$a\"; done; } > %s\n" % record)
    stub.chmod(0o755)
    return stub, record


def run_lib(tmp_path, snippet, extra_env=None):
    """Source the library under set -euo pipefail and run a snippet."""
    stub, record = make_stub(tmp_path)
    env = dict(os.environ, WORKSPACE=str(tmp_path), CC_BIN=str(stub), DELIVER_BIN="/usr/bin/true")
    env.pop("CC_JOB_ARGS_FILE", None)
    env.pop("CC_JOB_WORKDIR", None)
    env.update(extra_env or {})
    script = "set -euo pipefail\n. %s\n%s\n" % (LIB, snippet)
    completed = subprocess.run(["/bin/bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    lines = record.read_text().splitlines() if record.exists() else []
    return completed, lines


def test_default_command_line_is_the_legacy_one(tmp_path):
    _completed, lines = run_lib(tmp_path, 'run_cc_job "x-job" "claude-sonnet-5-5" "recurring/x.md" || true')
    assert lines[0] == str(tmp_path.resolve()) or lines[0] == str(tmp_path)
    assert lines[1:] == ["--permission-mode", "bypassPermissions", "--model", "claude-sonnet-5-5", "--verbose", "--print",
                         "Read recurring/x.md and execute the job."]


def test_args_file_and_workdir_replace_only_the_permission_arguments(tmp_path):
    args_file = tmp_path / "cc-args.txt"
    args_file.write_text("--agent\nsecurity-scan-reviewer\n--permission-mode\ndontAsk\n--settings\n/x y/settings.json\n")
    workdir = tmp_path / "agent home"
    workdir.mkdir()
    _completed, lines = run_lib(tmp_path, 'run_cc_job "x-job" "m" "/abs/instr.md" || true',
                                {"CC_JOB_ARGS_FILE": str(args_file), "CC_JOB_WORKDIR": str(workdir)})
    assert lines[0] == str(workdir.resolve()) or lines[0] == str(workdir)
    assert lines[1:] == ["--agent", "security-scan-reviewer", "--permission-mode", "dontAsk", "--settings", "/x y/settings.json",
                         "--model", "m", "--verbose", "--print", "Read /abs/instr.md and execute the job."]


def test_empty_args_file_fails_closed_instead_of_bypassing(tmp_path):
    args_file = tmp_path / "empty.txt"
    args_file.write_text("")
    completed, lines = run_lib(tmp_path, 'run_cc_job "x-job" "m" "x.md"', {"CC_JOB_ARGS_FILE": str(args_file)})
    assert completed.returncode != 0 and lines == []


OTHER_TRIGGERS = sorted(path for path in SCRIPTS.glob("trigger-*-claude-code.sh") if "security-scan" not in path.name)


@pytest.mark.parametrize("trigger", OTHER_TRIGGERS, ids=lambda path: path.name)
def test_other_triggers_never_set_the_restricted_variables(trigger):
    text = trigger.read_text()
    assert "CC_JOB_ARGS_FILE" not in text and "CC_JOB_WORKDIR" not in text


@pytest.mark.parametrize("name,model,instruction", [
    ("model-watch", "claude-sonnet-5-5", "recurring/model-watch.md"),
    ("news-brief", "claude-sonnet-5-5", "recurring/news-brief.md"),
    ("inbox-triage", "claude-sonnet-5-5", "recurring/inbox-triage.md"),
])
def test_other_triggers_end_to_end_keep_the_legacy_command_line(tmp_path, name, model, instruction):
    stub, record = make_stub(tmp_path)
    env = dict(os.environ, WORKSPACE=str(tmp_path), CC_BIN=str(stub), DELIVER_BIN="/usr/bin/true")
    env.pop("CC_JOB_ARGS_FILE", None)
    env.pop("CC_JOB_WORKDIR", None)
    subprocess.run(["/bin/bash", str(SCRIPTS / ("trigger-%s-claude-code.sh" % name))], env=env, capture_output=True, timeout=60)
    lines = record.read_text().splitlines()
    assert lines[1:] == ["--permission-mode", "bypassPermissions", "--model", model, "--verbose", "--print",
                         "Read %s and execute the job." % instruction]


def test_restricted_run_with_zero_timeout_returns_to_the_caller(tmp_path):
    # N3: with CC_JOB_TIMEOUT_SECONDS=0 run_with_timeout runs the command in the foreground; the
    # working-folder helper must not exec over the caller (the trigger's guard runs after it).
    workdir = tmp_path / "agent-home"
    workdir.mkdir()
    args_file = tmp_path / "args.txt"
    args_file.write_text("--permission-mode\ndontAsk\n")
    completed, lines = run_lib(
        tmp_path,
        'run_cc_job "x-job" "m" "recurring/x.md" || true\necho "CALLER-CONTINUED cwd=$PWD"',
        extra_env={"CC_JOB_ARGS_FILE": str(args_file), "CC_JOB_WORKDIR": str(workdir), "CC_JOB_TIMEOUT_SECONDS": "0"})
    assert lines and lines[0] == str(workdir)
    assert "CALLER-CONTINUED" in completed.stdout + read_logs(tmp_path), completed.stderr
    assert "cwd=%s" % workdir not in completed.stdout + read_logs(tmp_path)


def read_logs(tmp_path):
    """Everything run_cc_job's setup_logging redirected into logs/x-job/."""
    return "".join(path.read_text() for path in (tmp_path / "logs").rglob("*") if path.is_file())
