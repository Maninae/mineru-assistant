"""Two installs side by side under one home folder, built only through the real CLI.

Root A sits at `<home>/.mineru` (the default root, so B's `profile init`
census finds it); root B at `<home>/.assistant-two`. A pins a Google account,
B sets `claude_config_dir`. After `profile init` + `profile install --apply`
for each, nothing in either root may point at the other: labels, Keychain
accounts, ports, pid files, inject queues, paths, and session settings are
all disjoint. Every CLI call is a subprocess with a scrubbed env, so the
machine's real install is never read.
"""

import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CLI = [sys.executable, "-c", "from mineru_cli.app import main; main()"]
SKIP_TOP_LEVEL = {"profiles", "cache", "logs", "engine"}


def mineru(argv: List[str], *, home: Path, root: Path) -> subprocess.CompletedProcess:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "MINERU_HOME": str(root),
        "MINERU_MACHINE_CENSUS_HOME": str(home),
        "PYTHONPATH": str(REPO_ROOT),
    }
    result = subprocess.run(CLI + argv, env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, f"{argv}\n{result.stdout}\n{result.stderr}"
    return result


def init_and_install(home: Path, root: Path, name: str, extra_init: List[str], extra_yaml: Dict) -> None:
    root.mkdir(parents=True)
    mineru(
        [
            "profile", "init", "--name", name, "--persona", name.capitalize(),
            "--owner-new-handle", f"{name}-owner", "--owner-new-display", f"{name.capitalize()} Owner",
            "--owner-new-telegram", "4242", "--timezone", "America/Denver",
            "--no-input", "--skip-integrations", *extra_init,
        ],
        home=home,
        root=root,
    )
    if extra_yaml:
        profile_yaml = root / "profiles" / name / "profile.yaml"
        data = yaml.safe_load(profile_yaml.read_text(encoding="utf-8"))
        data.update(extra_yaml)
        profile_yaml.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    mineru(["profile", "install", "--target", str(root), "--apply"], home=home, root=root)


def plists(root: Path) -> Dict[str, dict]:
    out = {}
    for path in sorted((root / "launchd").glob("*.plist")):
        with open(path, "rb") as handle:
            out[path.name] = plistlib.load(handle)
    return out


def envs(root: Path) -> Dict[str, dict]:
    return {name: p.get("EnvironmentVariables", {}) for name, p in plists(root).items()}


def rendered_files(root: Path) -> List[Path]:
    """Every regular file the install wrote (symlinked dirs and profiles/ skipped)."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel = Path(dirpath).relative_to(root)
        if rel.parts and rel.parts[0] in SKIP_TOP_LEVEL:
            dirnames[:] = []
            continue
        for filename in filenames:
            path = Path(dirpath) / filename
            if not path.is_symlink() and path.name != "people.yaml":
                found.append(path)
    return found


@pytest.fixture(scope="module")
def two_roots(tmp_path_factory: pytest.TempPathFactory) -> Dict[str, object]:
    home = tmp_path_factory.mktemp("home").resolve()
    root_a = home / ".mineru"
    root_b = home / ".assistant-two"
    init_and_install(home, root_a, "wren", ["--google-account", "wren@example.test"], {})
    init_and_install(home, root_b, "kestrel", [], {"claude_config_dir": str(home / ".claude-two")})
    return {"home": home, "a": root_a, "b": root_b}


def test_labels_accounts_and_queues_are_disjoint(two_roots) -> None:
    a, b = two_roots["a"], two_roots["b"]
    labels_a = {p["Label"] for p in plists(a).values()}
    labels_b = {p["Label"] for p in plists(b).values()}
    assert labels_a and labels_b and not labels_a & labels_b
    assert all(label.startswith("com.wren.") for label in labels_a)
    assert all(label.startswith("com.kestrel.") for label in labels_b)
    for root, account in ((a, "wren"), (b, "kestrel")):
        for name, env in envs(root).items():
            if "MINERU_KEYCHAIN_ACCOUNT" in env:
                assert env["MINERU_KEYCHAIN_ACCOUNT"] == account, name
            if "MINERU_INJECT_QUEUE_DIR" in env:
                assert env["MINERU_INJECT_QUEUE_DIR"] == f"{root}/cache/inject-queue", name


def ports_and_pids(root: Path):
    browser_ports, pid_files, webapp_ports = set(), set(), set()
    for env in envs(root).values():
        if "MINERU_BROWSER_PORT" in env:
            browser_ports.add(env["MINERU_BROWSER_PORT"])
            pid_files.add(env["MINERU_BROWSER_PID_FILE"])
        if "MINERU_WEBAPP_PORT" in env:
            webapp_ports.add(env["MINERU_WEBAPP_PORT"])
    return browser_ports, pid_files, webapp_ports


def test_ports_and_pid_files_are_disjoint(two_roots) -> None:
    a, b = two_roots["a"], two_roots["b"]
    browser_a, pids_a, web_a = ports_and_pids(a)
    browser_b, pids_b, web_b = ports_and_pids(b)
    assert len(browser_a) == len(browser_b) == 1 and browser_a != browser_b
    assert len(web_a) == len(web_b) == 1 and web_a != web_b
    assert pids_a == {f"{a}/cache/browser-server.pid"}
    assert pids_b == {f"{b}/cache/browser-server.pid"}
    profile_b = yaml.safe_load((b / "profiles" / "kestrel" / "profile.yaml").read_text(encoding="utf-8"))
    assert profile_b["imessage_enabled"] is False  # A exists on the same machine


def test_no_rendered_file_mentions_the_other_install(two_roots) -> None:
    a, b = two_roots["a"], two_roots["b"]
    for mine, other, other_prefix in ((a, b, "com.kestrel"), (b, a, "com.wren")):
        other_ports = set().union(*ports_and_pids(other)[0::2])
        for path in rendered_files(mine):
            text = path.read_text(encoding="utf-8", errors="replace")
            assert str(other) not in text, f"{path} names {other}"
            assert other_prefix not in text, f"{path} names {other_prefix}"
        machine_readable = [mine / ".claude" / "settings.json"] + sorted((mine / "launchd").glob("*.plist"))
        for path in machine_readable:
            text = path.read_text(encoding="utf-8")
            for port in other_ports:
                assert f">{port}<" not in text and f'"{port}"' not in text, f"{path} has port {port}"


def test_session_settings_carry_each_install(two_roots) -> None:
    home, a, b = two_roots["home"], two_roots["a"], two_roots["b"]
    settings_a = json.loads((a / ".claude" / "settings.json").read_text(encoding="utf-8"))
    settings_b = json.loads((b / ".claude" / "settings.json").read_text(encoding="utf-8"))
    for settings, root, name in ((settings_a, a, "wren"), (settings_b, b, "kestrel")):
        env = settings["env"]
        assert env["MINERU_HOME"] == str(root)
        assert env["MINERU_KEYCHAIN_ACCOUNT"] == name
        assert env["MINERU_PROFILE"] == name
        assert env["LAUNCHD_LABEL_PREFIX"] == f"com.{name}."
        assert env["MINERU_BROWSER_PID_FILE"] == f"{root}/cache/browser-server.pid"
        assert "CLAUDE_CONFIG_DIR" not in env  # Claude Code ignores it in project settings
    assert settings_a["env"]["GOG_ACCOUNT"] == "wren@example.test"
    assert "GOG_ACCOUNT" not in settings_b["env"]
    assert "claudeMdExcludes" not in settings_a
    assert settings_b["claudeMdExcludes"] == [f"{home}/.claude/**"]


def test_path_order_and_conditional_keys(two_roots) -> None:
    home, a, b = two_roots["home"], two_roots["a"], two_roots["b"]
    for root in (a, b):
        for name, env in envs(root).items():
            if "PATH" in env:
                assert env["PATH"].split(":")[0] == f"{root}/bin", name
    env_a, env_b = envs(a), envs(b)
    for name, env in env_a.items():
        assert "CLAUDE_CONFIG_DIR" not in env, name
        if "MINERU_HOME" in env and "MINERU_INJECT_QUEUE_DIR" in env:
            assert env.get("GOG_ACCOUNT") == "wren@example.test", name
    for name, env in env_b.items():
        assert "GOG_ACCOUNT" not in env, name
        if "MINERU_INJECT_QUEUE_DIR" in env:
            assert env["CLAUDE_CONFIG_DIR"] == f"{home}/.claude-two", name
    daemon_b = env_b["com.kestrel.telegram-daemon.plist"]
    assert daemon_b["LANDLINE_CC_PROJECT_DIR"].startswith(f"{home}/.claude-two/projects/")
    assert daemon_b["LAUNCHD_LABEL_PREFIX"] == "com.kestrel."
    assert env_b["com.kestrel.webapp.plist"]["LAUNCHD_LABEL_PREFIX"] == "com.kestrel."


@pytest.mark.skipif(shutil.which("plutil") is None, reason="plutil is macOS-only")
def test_every_rendered_plist_lints(two_roots) -> None:
    for root in (two_roots["a"], two_roots["b"]):
        paths = [str(p) for p in sorted((root / "launchd").glob("*.plist"))]
        result = subprocess.run(["plutil", "-lint", *paths], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout
