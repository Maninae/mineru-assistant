"""Second-install behaviour of the shell-facing entry points.

Each test drives the real script (subprocess or SourceFileLoader) with a
scrubbed environment, so nothing here reads the machine's live install:
  - `bin/gog-firewall` pins `GOG_ACCOUNT` (never on `gog auth`);
  - `bin/browser` / `browser/config.py` per-install pid file + legacy fallback;
  - `bin/restart-daemon.sh` label prefix resolution;
  - `lib/keychain_account.{py,sh}` fallback warnings.
"""

import importlib.util
import logging
import os
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Dict, List

import pytest

from lib.keychain_account import resolve_keychain_account

REPO_ROOT = Path(__file__).resolve().parent.parent
BASE_PATH = "/usr/bin:/bin"


def run(argv: List[str], env: Dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)


def load_script(name: str, path: Path):
    loader = SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- gog-firewall account pinning ---------------------------------------------


@pytest.fixture()
def fake_gog_path(tmp_path: Path) -> str:
    """A PATH whose `gog` prints its argv (one line, as a write command would)."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    fake = bin_dir / "gog"
    fake.write_text('#!/bin/sh\necho "ARGV: $*"\n', encoding="utf-8")
    fake.chmod(0o755)
    return f"{bin_dir}:{BASE_PATH}"


@pytest.mark.parametrize(
    "gog_account, argv, expected_prefix",
    [
        ("b@example.test", ["gmail", "send", "--to", "x@example.test"], "ARGV: --account=b@example.test gmail send"),
        ("b@example.test", ["auth", "status"], "ARGV: auth status"),
        ("b@example.test", ["--account=c@example.test", "gmail", "send"], "ARGV: --account=c@example.test gmail send"),
        (None, ["gmail", "send"], "ARGV: gmail send"),
    ],
)
def test_gog_firewall_pins_account(fake_gog_path: str, tmp_path: Path, gog_account, argv, expected_prefix) -> None:
    env = {"PATH": fake_gog_path, "HOME": str(tmp_path)}
    if gog_account:
        env["GOG_ACCOUNT"] = gog_account
    result = run([sys.executable, str(REPO_ROOT / "bin" / "gog-firewall"), *argv], env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(expected_prefix), result.stdout


def test_pin_account_helper_leaves_argv_alone_without_env() -> None:
    module = load_script("si_gog_firewall", REPO_ROOT / "bin" / "gog-firewall")
    assert module._pin_account(["gmail", "search", "x"], environ={}) == ["gmail", "search", "x"]
    pinned = module._pin_account(["gmail", "search", "x"], environ={"GOG_ACCOUNT": "a@example.test"})
    assert pinned[0] == "--account=a@example.test"
    # The read pipeline still finds (noun, verb) after the injected flag.
    assert module._strip_gog_global_flags(pinned)[:2] == ["gmail", "search"]


# --- browser pid file ------------------------------------------------------------


def bin_browser_namespace(env: Dict[str, str]) -> dict:
    """Execute bin/browser's module level (everything before main) under `env`."""
    script = REPO_ROOT / "bin" / "browser"
    source = script.read_text(encoding="utf-8").split('\nif __name__ == "__main__":')[0]
    saved = os.environ.copy()
    try:
        os.environ.clear()
        os.environ.update(env)
        namespace = {"__file__": str(script), "__name__": "si_browser_probe"}
        exec(compile(source, str(script), "exec"), namespace)  # noqa: S102
    finally:
        os.environ.clear()
        os.environ.update(saved)
    return namespace


def test_bin_browser_default_pid_file_is_per_install(tmp_path: Path) -> None:
    ns = bin_browser_namespace({"PATH": BASE_PATH, "MINERU_HOME": str(tmp_path)})
    assert ns["PID_FILE"] == str(tmp_path / "cache" / "browser-server.pid")
    assert ns["_pid_files_to_check"]() == [ns["PID_FILE"], "/tmp/mineru-browser-server.pid"]


def test_bin_browser_skips_legacy_pid_on_own_port(tmp_path: Path) -> None:
    ns = bin_browser_namespace({"PATH": BASE_PATH, "MINERU_HOME": str(tmp_path), "MINERU_BROWSER_PORT": "9472"})
    assert ns["_pid_files_to_check"]() == [str(tmp_path / "cache" / "browser-server.pid")]


def test_bin_browser_sees_server_through_legacy_pid(tmp_path: Path) -> None:
    ns = bin_browser_namespace({"PATH": BASE_PATH, "MINERU_HOME": str(tmp_path)})
    legacy = tmp_path / "legacy.pid"
    legacy.write_text(str(os.getpid()), encoding="utf-8")  # a live pid
    ns["LEGACY_PID_FILE"] = str(legacy)
    ns["_check_health"] = lambda: None  # no server answering
    assert ns["_server_running"]() is True
    legacy.write_text("999999", encoding="utf-8")  # dead pid
    assert ns["_server_running"]() is False


def test_browser_config_pid_files(tmp_path: Path) -> None:
    probe = "import browser.config as c; print(c.PID_FILE); print(c.pid_files_to_check())"
    env = {"PATH": BASE_PATH, "HOME": str(tmp_path), "MINERU_HOME": str(tmp_path / "root"), "PYTHONPATH": str(REPO_ROOT)}
    default_port = run([sys.executable, "-c", probe], env)
    assert default_port.returncode == 0, default_port.stderr
    pid_line, files_line = default_port.stdout.splitlines()
    assert pid_line == str(tmp_path / "root" / "cache" / "browser-server.pid")
    assert "/tmp/mineru-browser-server.pid" in files_line
    own_port = run([sys.executable, "-c", probe], {**env, "MINERU_BROWSER_PORT": "9475"})
    assert "/tmp/mineru-browser-server.pid" not in own_port.stdout.splitlines()[1]


# --- restart-daemon.sh label --------------------------------------------------------


@pytest.fixture()
def fake_landline_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "landline"
    (repo / "deploy").mkdir(parents=True)
    restart = repo / "deploy" / "restart.sh"
    restart.write_text('#!/bin/bash\necho "LABEL=$LANDLINE_LABEL"\necho "PLIST=$LANDLINE_PLIST"\n', encoding="utf-8")
    restart.chmod(0o755)
    return repo


@pytest.mark.parametrize(
    "extra_env, label",
    [
        ({"LAUNCHD_LABEL_PREFIX": "com.two.", "MINERU_LAUNCHD_PREFIX": "com.ignored"}, "com.two.telegram-daemon"),
        ({"MINERU_LAUNCHD_PREFIX": "com.two"}, "com.two.telegram-daemon"),
        ({}, "com.mineru.telegram-daemon"),
    ],
)
def test_restart_daemon_label(fake_landline_repo: Path, tmp_path: Path, extra_env, label) -> None:
    env = {"PATH": BASE_PATH, "HOME": str(tmp_path), "LANDLINE_REPO": str(fake_landline_repo), **extra_env}
    result = run(["/bin/bash", str(REPO_ROOT / "bin" / "restart-daemon.sh")], env)
    assert result.returncode == 0, result.stderr
    assert f"LABEL={label}" in result.stdout


def test_restart_daemon_warns_on_default_label_for_other_root(fake_landline_repo: Path, tmp_path: Path) -> None:
    env = {"PATH": BASE_PATH, "HOME": str(tmp_path), "LANDLINE_REPO": str(fake_landline_repo), "MINERU_HOME": str(tmp_path / "two")}
    result = run(["/bin/bash", str(REPO_ROOT / "bin" / "restart-daemon.sh")], env)
    assert "falling back to com.mineru." in result.stderr


# --- Keychain account fallback --------------------------------------------------------


def test_keychain_account_env_wins_quietly(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert resolve_keychain_account("t", environ={"MINERU_KEYCHAIN_ACCOUNT": "two", "MINERU_HOME": "/elsewhere"}) == "two"
    assert not caplog.records


def test_keychain_account_fallback_quiet_for_default_root(caplog: pytest.LogCaptureFixture) -> None:
    default_root = os.path.join(os.path.expanduser("~"), ".mineru")
    with caplog.at_level(logging.WARNING):
        assert resolve_keychain_account("t", environ={"MINERU_HOME": default_root}) == "mineru"
        assert resolve_keychain_account("t", environ={}) == "mineru"
    assert not caplog.records


def test_keychain_account_fallback_warns_for_other_root(caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    with caplog.at_level(logging.WARNING):
        assert resolve_keychain_account("deliver-output", environ={"MINERU_HOME": str(tmp_path)}) == "mineru"
    assert "deliver-output" in caplog.text and "not the default install" in caplog.text


@pytest.mark.parametrize(
    "extra_env, expected, warns",
    [
        ({"SLACK_KEYCHAIN_ACCOUNT": "slackacct"}, "slackacct", False),
        ({"MINERU_KEYCHAIN_ACCOUNT": "two"}, "two", False),
        ({"MINERU_HOME": "/somewhere/else"}, "mineru", True),
        ({}, "mineru", False),
    ],
)
def test_shell_keychain_helper(tmp_path: Path, extra_env, expected, warns) -> None:
    script = f'. "{REPO_ROOT}/lib/keychain_account.sh"; mineru_keychain_account slack-read SLACK_KEYCHAIN_ACCOUNT'
    result = run(["/bin/bash", "-c", script], {"PATH": BASE_PATH, "HOME": str(tmp_path), **extra_env})
    assert result.stdout == expected
    assert ("warning:" in result.stderr) is warns
