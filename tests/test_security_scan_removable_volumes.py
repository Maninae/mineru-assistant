"""Security scan S7: nothing under /Volumes is ever stat'ed, listed, opened, hashed, or code-signed.

A spy wraps the filesystem entry points; every path argument is resolved (with the real
functions) and any access that lands under /Volumes, directly or through a symlink, is
recorded. The volume paths here do not exist; what matters is that the scan never tries.
Running executables and launchd programs on a removable volume become `review` findings.
"""

import builtins
import io
import os
import plistlib
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import bounded_io, process_inventory  # noqa: E402
from security_scan.agent_tree_hashing import hash_directory_tree  # noqa: E402
from security_scan.collectors import installed_software, persistence, processes, python_startup_hooks  # noqa: E402
from security_scan.indicator_checks import IndicatorCheckError, evaluate_check  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.model import CollectorResult  # noqa: E402
from security_scan.process_inventory import ProcessRecord  # noqa: E402
from security_scan.project_tree import walk_project_roots  # noqa: E402
from security_scan.socket_table import SocketRow  # noqa: E402

VOLUME = "/Volumes/__security_scan_test_volume__"
REAL = {name: getattr(os, name) for name in ("stat", "lstat", "scandir", "listdir", "open")}
REAL_BUILTIN_OPEN = builtins.open
REAL_REALPATH = os.path.realpath


@pytest.fixture
def volume_spy(monkeypatch):
    """Record any filesystem access whose resolved path is under /Volumes."""
    touched = []
    state = {"inside": False}

    def resolved(path):
        if state["inside"] or isinstance(path, int):
            return ""
        state["inside"] = True
        try:
            text = os.fsdecode(path)
            for name in ("stat", "lstat", "scandir", "listdir", "open"):
                setattr(os, name, REAL[name])
            return REAL_REALPATH(text)
        finally:
            for name in ("stat", "lstat", "scandir", "listdir", "open"):
                setattr(os, name, spies[name])
            state["inside"] = False

    def spy_for(name, real):
        def spy(path=".", *args, **kwargs):
            # lstat reads the link itself, not its target, so only its directory is resolved.
            if name == "lstat" and not isinstance(path, int):
                text = os.fsdecode(path)
                target = os.path.join(resolved(os.path.dirname(text) or "."), os.path.basename(text))
            else:
                target = resolved(path)
            if os.fsdecode(path if not isinstance(path, int) else "").startswith("/Volumes/") or target.startswith("/Volumes/"):
                touched.append((name, os.fsdecode(path)))
                raise PermissionError("test: removable volume access")
            return real(path, *args, **kwargs)
        return spy

    spies = {name: spy_for(name, REAL[name]) for name in REAL}
    for name, spy in spies.items():
        monkeypatch.setattr(os, name, spy)
    builtin_spy = spy_for("builtin_open", REAL_BUILTIN_OPEN)
    monkeypatch.setattr(builtins, "open", builtin_spy)
    monkeypatch.setattr(io, "open", builtin_spy)
    commands = []
    real_run = bounded_io.run_command

    def run_spy(argv, *args, **kwargs):
        if any(str(argument).startswith("/Volumes/") for argument in argv):
            commands.append(argv)
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(bounded_io, "run_command", run_spy)
    monkeypatch.setattr(process_inventory, "run_command", run_spy)
    return touched, commands


def make_home(tmp_path):
    """A home with symlinks into the (nonexistent) volume in every place the scan looks."""
    home = tmp_path / "home"
    (home / "repo").mkdir(parents=True)
    (home / "repo" / "models").symlink_to(VOLUME + "/models")
    (home / "repo" / ".venv").symlink_to(VOLUME + "/venv")
    (home / "skills").mkdir()
    (home / "skills" / "weights").symlink_to(VOLUME + "/weights")
    (home / ".ollama").symlink_to(VOLUME + "/ollama")
    return home


def test_no_volume_access_and_review_findings_for_volume_programs(tmp_path, monkeypatch, volume_spy):
    touched, commands = volume_spy
    home = make_home(tmp_path)
    context = MachineContext(home=home, mineru_home=home, project_roots=[home / "repo"], today="d")
    context.processes = {7: ProcessRecord(7, 1, "user", VOLUME + "/bin/agent")}
    context.sockets = [SocketRow("tcp4", "127.0.0.1", "8000", "*", "*", "LISTEN", "agent", 7)]
    process_result = processes.collect(context)
    assert any(violation["rule"] == "executable_on_removable_volume" and violation["severity_hint"] == "review"
               for violation in process_result.violations)

    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    with REAL_BUILTIN_OPEN(agents / "x.plist", "wb") as handle:
        plistlib.dump({"Label": "com.example.x", "ProgramArguments": [VOLUME + "/run.sh"]}, handle)
    monkeypatch.setattr(persistence, "LAUNCHD_DIRECTORIES", {"user-agents": agents})
    launchd_result = CollectorResult()
    persistence.collect_launchd(launchd_result)
    assert any(violation["rule"] == "launchd_program_on_removable_volume" for violation in launchd_result.violations)

    monkeypatch.setattr(installed_software, "APPLICATION_DIRECTORIES", (home,))
    (home / "Linked.app").symlink_to(VOLUME + "/Linked.app")
    installed_software.collect_applications(context, CollectorResult())

    tree = walk_project_roots([home / "repo", Path(VOLUME)], 3)
    assert tree.venv_roots == []
    hash_directory_tree(home / "skills")
    hash_directory_tree(Path(VOLUME + "/skill"))
    context.project_tree = tree
    python_startup_hooks.collect(context)
    assert evaluate_check({"type": "path_exists", "path": str(home / ".ollama" / "id_ed25519")}, context) == []
    with pytest.raises(IndicatorCheckError):
        evaluate_check({"type": "path_glob", "pattern": str(home / ".ollama" / "*")}, context)
    assert touched == [] and commands == []
