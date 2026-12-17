"""Security scan S7: `$TMPDIR` in watch-list paths expands from the OS (confstr _CS_DARWIN_USER_TEMP_DIR),
never from the environment, so the seed `$TMPDIR/.stk_*` check works in the wrapper's emptied
environment and under launchd."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.collectors.known_bad_indicators import make_collector  # noqa: E402
from security_scan.config import INDICATORS_TEMPLATE  # noqa: E402
from security_scan.indicator_checks import expand_path_text, glob_problem  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402

DARWIN_USER_TEMP_DIR = 65537


def test_expansion_ignores_the_environment(monkeypatch):
    monkeypatch.delenv("TMPDIR", raising=False)
    expected = os.confstr(DARWIN_USER_TEMP_DIR).rstrip("/")
    assert expand_path_text("$TMPDIR/.stk_x") == expected + "/.stk_x"
    monkeypatch.setenv("TMPDIR", "/attacker/chosen/")
    assert expand_path_text("$TMPDIR/.stk_x") == expected + "/.stk_x"
    assert glob_problem("$TMPDIR/.stk_*") == ""


def test_seed_list_evaluates_without_errors_when_tmpdir_is_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("TMPDIR", raising=False)
    context = MachineContext(home=tmp_path, mineru_home=tmp_path, project_roots=[], today="2026-01-02")
    result = make_collector(INDICATORS_TEMPLATE)(context)
    assert not [error for error in result.errors if "refused" in error or "TMPDIR" in error], result.errors


def test_wrapper_check_indicators_in_an_empty_environment(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "scripts").mkdir(parents=True)
    for name in ("security_scan", "health_watchdog", "security-scan-tool.sh"):
        (workspace / "scripts" / name).symlink_to(SCRIPTS_DIR / name)
    (workspace / "security").mkdir()
    shutil.copyfile(str(INDICATORS_TEMPLATE), str(workspace / "security" / "indicators.json"))
    (workspace / "config").mkdir()
    (workspace / "config" / "security-scan.json").write_text(json.dumps({"project_roots": []}))
    completed = subprocess.run(["/usr/bin/env", "-i", "PATH=/usr/bin:/bin:/usr/sbin:/sbin", "HOME=%s" % tmp_path,
                                "/bin/bash", str(workspace / "scripts" / "security-scan-tool.sh"), "check-indicators"],
                               capture_output=True, text=True, timeout=180)
    assert completed.returncode == 0, completed.stderr
    assert "cursor-trojanized-claude-code-extension-2026-10: no match" in completed.stdout
    assert "refused" not in completed.stdout
