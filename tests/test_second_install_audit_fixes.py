"""Regression tests for the second-install audit findings.

  1. Web app passphrase / Web Push Keychain slots follow one rule:
     `<keychain_account>-webapp-passphrase-hash`, `<keychain_account>-webpush-vapid-private`.
  2. The machine census survives malformed LaunchAgents plists.
  3. Claude Code's transcript-folder name replaces every non-alphanumeric.
  4. Session settings drop engine-owned keys the profile no longer sets.
  5. op-relogin-fill and the web app passphrase gate refuse to guess an account.
  6. gog pinning looks only at global-flag positions; one CLAUDE_CONFIG_DIR
     validator; a clear error for a `.claude` link leaving the root;
     USER_CLAUDE_HOME follows claude_config_dir when not set explicitly.
"""

import dataclasses
import json
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from lib.keychain_account import (
    KeychainAccountUnresolved,
    require_keychain_account,
    webapp_passphrase_service,
    webpush_vapid_service,
)
from mineru_cli.cron.config import get_job, load_cron_config
from mineru_cli.cron.plist import render_plist
from mineru_cli.install.context import build_render_context, encode_claude_project_dir_name
from mineru_cli.install.plan import build_plan
from mineru_cli.install.plan_types import HydrationError
from mineru_cli.install.renderer import render_template
from mineru_cli.install.session_settings import render_session_settings
from mineru_cli.profile.loader import load_active_profile
from mineru_cli.profile.machine_census import take_machine_census
from mineru_cli.profile.new_install_defaults import starter_template_extras

REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PROFILE_BASE = REPO_ROOT / "tests" / "fixtures" / "seed_profile_base"


def seed(**extras):
    profile = load_active_profile("mineru", base_dir=SEED_PROFILE_BASE)
    return dataclasses.replace(profile, extras={**profile.extras, **extras}) if extras else profile


def run_py(code: str, env: dict) -> subprocess.CompletedProcess:
    base = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(REPO_ROOT)}
    return subprocess.run([sys.executable, "-c", code], env={**base, **env}, capture_output=True, text=True, timeout=60)


# --- 1. Keychain slot naming -------------------------------------------------


def test_slot_names_follow_the_account() -> None:
    assert webpush_vapid_service("two") == "two-webpush-vapid-private"
    assert webapp_passphrase_service("two") == "two-webapp-passphrase-hash"
    # The default account keeps the names every existing install already uses.
    assert webpush_vapid_service("mineru") == "mineru-webpush-vapid-private"
    assert webapp_passphrase_service("mineru") == "mineru-webapp-passphrase-hash"


def test_push_send_slot_follows_account(tmp_path: Path) -> None:
    code = "import push_send as p; print(p.KEYCHAIN_ACCOUNT, p.KEYCHAIN_SERVICE)"
    env = {"HOME": str(tmp_path), "PYTHONPATH": f"{REPO_ROOT}/scripts:{REPO_ROOT}"}
    two = run_py(code, {**env, "MINERU_KEYCHAIN_ACCOUNT": "two"})
    assert two.stdout.split() == ["two", "two-webpush-vapid-private"], two.stderr
    default = run_py(code, env)
    assert default.stdout.split() == ["mineru", "mineru-webpush-vapid-private"], default.stderr


def test_gen_vapid_slot_follows_account(tmp_path: Path) -> None:
    code = (
        "import importlib.util as u, sys; s=u.spec_from_file_location('g', sys.argv[1]); "
        "m=u.module_from_spec(s); s.loader.exec_module(m); print(m.KEYCHAIN_ACCOUNT, m.KEYCHAIN_SERVICE)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code, str(REPO_ROOT / "engine" / "app-deploy" / "gen-vapid.py")],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "MINERU_KEYCHAIN_ACCOUNT": "two"},
        capture_output=True, text=True, timeout=60,
    )
    assert result.stdout.split() == ["two", "two-webpush-vapid-private"], result.stderr


@pytest.mark.parametrize("account", ["mineru", "two"])
def test_set_passphrase_defaults_render_the_account(account: str) -> None:
    template = (REPO_ROOT / "engine" / "app-deploy" / "set-passphrase.sh.template").read_text(encoding="utf-8")
    rendered = render_template(template, {"PERSONA_NAME": "P", "KEYCHAIN_ACCOUNT": account, "USER_HOME": "/h", "LAUNCHD_PREFIX": "com.x"})
    assert f'SERVICE="${{PASSPHRASE_KEYCHAIN_SERVICE:-{account}-webapp-passphrase-hash}}"' in rendered
    assert f'ACCOUNT="${{PASSPHRASE_KEYCHAIN_ACCOUNT:-{account}}}"' in rendered


# --- 2. Census robustness ------------------------------------------------------


def test_census_skips_malformed_plists(tmp_path: Path) -> None:
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "truncated.plist").write_text('<?xml version="1.0"?><plist><dict><key>Label', encoding="utf-8")
    with open(agents / "nonstring.plist", "wb") as handle:
        plistlib.dump({"EnvironmentVariables": {"MINERU_HOME": 42}}, handle)
    census = take_machine_census(tmp_path / "new", home=tmp_path / "home")
    assert census.install_roots == []


# --- 3. Transcript folder name ---------------------------------------------------


def test_project_dir_name_replaces_every_non_alphanumeric() -> None:
    assert encode_claude_project_dir_name("/Users/a/.assistant_two") == "-Users-a--assistant-two"
    assert encode_claude_project_dir_name("/x/y z+1") == "-x-y-z-1"


def test_overlong_project_dir_name_is_refused() -> None:
    with pytest.raises(ValueError, match="200"):
        encode_claude_project_dir_name("/" + "a" * 250)


# --- 4. Session settings own their keys --------------------------------------------


def test_dropped_google_account_removes_engine_key_only() -> None:
    with_google = build_render_context(dataclasses.replace(seed(), google_account="g@example.test"), None, {"HOME": "/h"})
    first = json.loads(render_session_settings(json.dumps({"env": {"MINE": "1"}}), with_google))
    assert first["env"]["GOG_ACCOUNT"] == "g@example.test"
    without = build_render_context(seed(), None, {"HOME": "/h"})
    second = json.loads(render_session_settings(json.dumps(first), without))
    assert "GOG_ACCOUNT" not in second["env"]
    assert second["env"]["MINE"] == "1"


def test_dropped_claude_config_dir_removes_engine_exclude_only() -> None:
    with_dir = build_render_context(seed(claude_config_dir="/opt/cc"), None, {"HOME": "/h"})
    existing = json.dumps({"claudeMdExcludes": ["/mine/**"]})
    first = json.loads(render_session_settings(existing, with_dir))
    assert first["claudeMdExcludes"] == ["/mine/**", "/h/.claude/**"]
    second = json.loads(render_session_settings(json.dumps(first), build_render_context(seed(), None, {"HOME": "/h"})))
    assert second["claudeMdExcludes"] == ["/mine/**"]


# --- 5. Fail closed for the two security-sensitive consumers ----------------------------


def test_require_account_refuses_under_other_root(tmp_path: Path) -> None:
    with pytest.raises(KeychainAccountUnresolved, match="op-relogin-fill"):
        require_keychain_account("op-relogin-fill", environ={"MINERU_HOME": str(tmp_path)})
    assert require_keychain_account("x", environ={}) == "mineru"
    assert require_keychain_account("x", environ={"MINERU_HOME": str(tmp_path), "MINERU_KEYCHAIN_ACCOUNT": "two"}) == "two"


def test_op_relogin_fill_exits_without_account(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "op-relogin-fill.py"), "--help"],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "MINERU_HOME": str(tmp_path / "two")},
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode != 0
    assert "MINERU_KEYCHAIN_ACCOUNT" in result.stderr and "Traceback" not in result.stderr


def test_unlock_gate_refuses_without_account(tmp_path: Path) -> None:
    env = {"HOME": str(tmp_path), "MINERU_HOME": str(tmp_path / "two"), "PYTHONPATH": f"{REPO_ROOT}/app:{REPO_ROOT}"}
    refused = run_py("import unlock_gate", env)
    assert refused.returncode != 0 and "PASSPHRASE_KEYCHAIN_ACCOUNT" in refused.stderr
    ok = run_py("import unlock_gate as g; print(g.PASSPHRASE_KEYCHAIN_SERVICE)", {**env, "MINERU_KEYCHAIN_ACCOUNT": "two"})
    assert ok.stdout.strip() == "two-webapp-passphrase-hash", ok.stderr


# --- 6. Nits ----------------------------------------------------------------------------


def _gog_module():
    import importlib.util
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader("si_gog_fw_audit", str(REPO_ROOT / "bin" / "gog-firewall"))
    spec = importlib.util.spec_from_loader("si_gog_fw_audit", loader)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pin_ignores_account_tokens_after_the_subcommand() -> None:
    module = _gog_module()
    argv = ["gmail", "send", "--body", "--account=x@example.test"]
    assert module._pin_account(argv, environ={"GOG_ACCOUNT": "a@example.test"})[0] == "--account=a@example.test"
    explicit = ["--account", "c@example.test", "gmail", "send"]
    assert module._pin_account(explicit, environ={"GOG_ACCOUNT": "a@example.test"}) == explicit


def test_cron_plist_rejects_relative_claude_config_dir() -> None:
    profile = seed(claude_config_dir="relative/cc")
    with pytest.raises(ValueError, match="absolute"):
        render_plist(get_job(load_cron_config(profile), "morning-brief"), profile)


def test_claude_symlink_outside_root_has_its_own_message(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (root / ".claude").symlink_to(outside)
    profile_root = tmp_path / "profile"
    profile_root.mkdir()
    with pytest.raises(HydrationError, match=r"\.claude is a symlink"):
        build_plan(REPO_ROOT / "engine", root, {"LAUNCHD_PREFIX": "com.x"}, profile_root=profile_root)


def test_user_claude_home_follows_config_dir_unless_set() -> None:
    assert "user_claude_home" not in starter_template_extras("Owner")
    base = seed()
    extras = {k: v for k, v in base.extras.items() if k != "user_claude_home"}
    unset = dataclasses.replace(base, extras=extras)
    assert build_render_context(unset, None, {"HOME": "/h"})["USER_CLAUDE_HOME"] == "/h/.claude"
    with_dir = dataclasses.replace(base, extras={**extras, "claude_config_dir": "/opt/cc"})
    assert build_render_context(with_dir, None, {"HOME": "/h"})["USER_CLAUDE_HOME"] == "/opt/cc"
    explicit = dataclasses.replace(base, extras={**extras, "user_claude_home": "/x", "claude_config_dir": "/opt/cc"})
    assert build_render_context(explicit, None, {"HOME": "/h"})["USER_CLAUDE_HOME"] == "/x"
