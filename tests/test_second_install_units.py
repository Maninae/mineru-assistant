"""Unit tests for the second-install pieces in the CLI package.

Covers, one concern per section:
  - render context: ports, browser pid file, Google account, Claude config dir;
  - `.claude/settings.json` merge (pure function + the install action);
  - machine census and port picking;
  - `profile init` layout (first profile owns its root), ports, starter extras,
    iMessage gate, engine link;
  - `mineru cron` plists and the setup checklist's Keychain account.
"""

import dataclasses
import json
import os
import plistlib
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from mineru_cli.cron.config import get_job, load_cron_config
from mineru_cli.cron.plist import render_plist
from mineru_cli.install.apply import apply_plan
from mineru_cli.install.context import build_render_context, encode_claude_project_dir_name
from mineru_cli.install.plan_types import (
    HydrationAction,
    HydrationActionKind,
    HydrationError,
    HydrationPlan,
)
from mineru_cli.install.session_settings import (
    build_claude_md_excludes,
    build_session_env,
    merge_session_settings,
)
from mineru_cli.profile.loader import load_active_profile
from mineru_cli.profile.machine_census import (
    MachineCensus,
    pick_install_ports,
    pick_port,
    take_machine_census,
)
from mineru_cli.profile.new_install_defaults import ensure_engine_link
from mineru_cli.profile.onboarding import NewHuman, ProfileSpec, create_profile
from mineru_cli.profile.runtime_ports import coerce_port
from mineru_cli.verbs.setup import _keychain_account_for_profile

REPO_ROOT = Path(__file__).resolve().parent.parent
SEED_PROFILE_BASE = REPO_ROOT / "tests" / "fixtures" / "seed_profile_base"


def seed_profile(**extras_overrides: Any):
    """The synthetic seed profile, optionally with extra/overridden extras."""
    profile = load_active_profile("mineru", base_dir=SEED_PROFILE_BASE)
    if not extras_overrides:
        return profile
    return dataclasses.replace(profile, extras={**profile.extras, **extras_overrides})


def context_for(profile, home: str = "/Users/example") -> Dict[str, Any]:
    return build_render_context(profile, connectors=None, env={"HOME": home})


# --- render context ---------------------------------------------------------


def test_context_defaults_match_single_install_values() -> None:
    profile = seed_profile()
    context = context_for(profile)
    workspace = str(profile.workspace_absolute).rstrip("/")
    assert context["WEBAPP_PORT"] == "5195"
    assert context["BROWSER_PORT"] == "9471"
    assert context["BROWSER_PID_FILE"] == f"{workspace}/cache/browser-server.pid"
    assert "GOG_ACCOUNT" not in context
    assert "CLAUDE_CONFIG_DIR" not in context
    assert context["PROFILE_NAME"] == profile.name


def test_context_takes_profile_ports_and_google_account() -> None:
    profile = dataclasses.replace(
        seed_profile(webapp_port=5301, browser_port="9601"), google_account="a@example.test"
    )
    context = context_for(profile)
    assert (context["WEBAPP_PORT"], context["BROWSER_PORT"]) == ("5301", "9601")
    assert context["GOG_ACCOUNT"] == "a@example.test"


@pytest.mark.parametrize("bad", [80, "nine", True, 70000])
def test_bad_port_fails_loud(bad: Any) -> None:
    with pytest.raises(ValueError):
        coerce_port(bad, field_name="browser_port")


def test_claude_config_dir_sets_landline_project_dir() -> None:
    profile = seed_profile(claude_config_dir="/Users/example/.claude-two/")
    context = context_for(profile)
    assert context["CLAUDE_CONFIG_DIR"] == "/Users/example/.claude-two"
    encoded = encode_claude_project_dir_name(str(Path(str(profile.workspace_absolute)).resolve()))
    assert context["LANDLINE_CC_PROJECT_DIR"] == f"/Users/example/.claude-two/projects/{encoded}"
    assert encode_claude_project_dir_name("/Users/a/.ws") == "-Users-a--ws"


def test_relative_claude_config_dir_is_rejected() -> None:
    with pytest.raises(ValueError, match="absolute"):
        context_for(seed_profile(claude_config_dir="~/.claude-two"))


# --- session settings ---------------------------------------------------------


def test_session_env_carries_install_identity() -> None:
    profile = dataclasses.replace(seed_profile(browser_port=9602), google_account="g@example.test")
    env = build_session_env(context_for(profile))
    assert env["MINERU_HOME"] == str(profile.workspace_absolute)
    assert env["MINERU_KEYCHAIN_ACCOUNT"] == profile.keychain_account
    assert env["MINERU_PROFILE"] == profile.name
    assert env["MINERU_BROWSER_PORT"] == "9602"
    assert env["LAUNCHD_LABEL_PREFIX"] == profile.launchd_label_prefix + "."
    assert env["MINERU_LAUNCHD_PREFIX"] == profile.launchd_label_prefix
    assert env["GOG_ACCOUNT"] == "g@example.test"
    assert "CLAUDE_CONFIG_DIR" not in env  # ignored by Claude Code in project settings


def test_excludes_only_with_claude_config_dir() -> None:
    assert build_claude_md_excludes(context_for(seed_profile())) == []
    with_dir = context_for(seed_profile(claude_config_dir="/opt/cc"), home="/Users/example")
    assert build_claude_md_excludes(with_dir) == ["/Users/example/.claude/**"]


def test_merge_keeps_foreign_keys_and_updates_engine_keys() -> None:
    existing = json.dumps(
        {
            "permissions": {"allow": ["Bash(ls)"]},
            "env": {"MY_OWN": "1", "MINERU_HOME": "/stale"},
            "claudeMdExcludes": ["/x/**"],
        }
    )
    merged = json.loads(
        merge_session_settings(existing, {"MINERU_HOME": "/new", "MINERU_PROFILE": "p"}, ["/x/**", "/y/**"])
    )
    assert merged["permissions"] == {"allow": ["Bash(ls)"]}
    assert merged["env"] == {"MY_OWN": "1", "MINERU_HOME": "/new", "MINERU_PROFILE": "p"}
    assert merged["claudeMdExcludes"] == ["/x/**", "/y/**"]


def test_merge_is_byte_stable_when_nothing_changes() -> None:
    hand_formatted = '{"env": {"MINERU_HOME": "/r"},   "model": "m"}'
    assert merge_session_settings(hand_formatted, {"MINERU_HOME": "/r"}, []) == hand_formatted


def test_merge_creates_file_text_when_absent() -> None:
    text = merge_session_settings(None, {"MINERU_HOME": "/r"}, [])
    assert json.loads(text) == {"env": {"MINERU_HOME": "/r"}}
    assert text.endswith("\n")


@pytest.mark.parametrize("bad", ["{not json", "[1, 2]", '{"env": []}'])
def test_merge_refuses_unreadable_settings(bad: str) -> None:
    with pytest.raises(ValueError):
        merge_session_settings(bad, {"MINERU_HOME": "/r"}, [])


def _settings_plan(target: Path, context: Dict[str, Any]) -> HydrationPlan:
    return HydrationPlan(
        actions=[
            HydrationAction(kind=HydrationActionKind.MKDIR, source=None, dest=target),
            HydrationAction(
                kind=HydrationActionKind.MERGE_SETTINGS,
                source=None,
                dest=target / ".claude" / "settings.json",
            ),
        ],
        context=context,
    )


def test_apply_merges_into_existing_settings(tmp_path: Path) -> None:
    target = tmp_path / "root"
    (target / ".claude").mkdir(parents=True)
    settings = target / ".claude" / "settings.json"
    settings.write_text(json.dumps({"permissions": {"allow": ["Read"]}}), encoding="utf-8")
    context = {"MINERU_HOME": str(target), "KEYCHAIN_ACCOUNT": "kc", "LAUNCHD_PREFIX": "com.kc"}

    first = apply_plan(_settings_plan(target, context), dry_run=False)
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["permissions"] == {"allow": ["Read"]}
    assert data["env"]["MINERU_KEYCHAIN_ACCOUNT"] == "kc"
    assert first.updated == 1

    again = apply_plan(_settings_plan(target, context), dry_run=False)
    assert again.updated == 0 and again.created == 0


def test_apply_refuses_symlinked_settings(tmp_path: Path) -> None:
    target = tmp_path / "root"
    (target / ".claude").mkdir(parents=True)
    elsewhere = target / "elsewhere.json"
    elsewhere.write_text("{}", encoding="utf-8")
    (target / ".claude" / "settings.json").symlink_to(elsewhere)
    with pytest.raises(HydrationError, match="symlink"):
        apply_plan(_settings_plan(target, {"MINERU_HOME": str(target)}), dry_run=False)


# --- machine census and ports ---------------------------------------------------


def _write_profile_yaml(root: Path, name: str, **fields: Any) -> None:
    profile_dir = root / "profiles" / name
    profile_dir.mkdir(parents=True)
    (profile_dir / "profile.yaml").write_text(yaml.safe_dump({"name": name, **fields}), encoding="utf-8")


def test_pick_port_skips_claimed_and_busy() -> None:
    busy = {5196}
    assert pick_port(5195, {5195}, is_free=lambda port: port not in busy) == 5197


def test_pick_install_ports_never_collide() -> None:
    census = MachineCensus(claimed_ports={5195, 9471})
    ports = pick_install_ports(census, is_free=lambda port: True)
    assert ports == {"webapp_port": 5196, "browser_port": 9472}


def test_census_reads_default_root_and_launch_agents(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_profile_yaml(home / ".mineru", "first")  # no ports: claims the defaults
    other_root = tmp_path / "other"
    _write_profile_yaml(other_root, "second", webapp_port=5300, browser_port=9500)
    agents = home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    with open(agents / "com.second.webapp.plist", "wb") as handle:
        plistlib.dump(
            {"Label": "com.second.webapp", "EnvironmentVariables": {"MINERU_HOME": str(other_root), "MINERU_BROWSER_PORT": "9501"}},
            handle,
        )
    new_root = tmp_path / "new"
    new_root.mkdir()

    census = take_machine_census(new_root, home=home)
    assert {5195, 9471, 5300, 9500, 9501} <= census.claimed_ports
    assert set(census.other_install_roots(new_root)) == {
        (home / ".mineru").resolve(),
        other_root.resolve(),
    }


def _spec(name: str) -> ProfileSpec:
    return ProfileSpec(
        name=name,
        persona=name.capitalize(),
        owner_handle="owner",
        timezone="America/Denver",
        new_human=NewHuman(handle="owner", display_name="Pat Owner", telegram_id=4242),
    )


def test_first_profile_owns_root_with_ports_and_extras(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    result = create_profile(
        _spec("wren"),
        workspace_root=root,
        profiles_base_dir=root / "profiles",
        census_home=tmp_path / "empty-home",
        port_free_probe=lambda port: True,
    )
    data = yaml.safe_load(result.profile_yaml_path.read_text(encoding="utf-8"))
    assert data["workspace_absolute"] == str(root)
    assert data["runtime_root"] == "shared"
    assert data["memory_root"] == str(root / "memory")
    assert (data["webapp_port"], data["browser_port"]) == (5195, 9471)
    assert data["user_full_name"] == "Pat Owner"
    assert "user_pronouns" in data and "persona_emoji" in data
    assert "imessage_enabled" not in data  # first install on an empty machine
    assert result.owns_root and result.other_install_roots == ()
    landline = json.loads((result.profile_root / "landline.json").read_text(encoding="utf-8"))
    assert landline["keychain_account"] == data["keychain_account"] == "wren"
    assert landline["launchd_label_prefix"] == data["launchd_label_prefix"] == "com.wren"
    assert set(landline) == {"keychain_account", "launchd_label_prefix", "profile_name", "agent_name", "user_name", "timezone"}
    # The loader accepts what init wrote.
    loaded = load_active_profile("wren", base_dir=root / "profiles")
    assert loaded.workspace_absolute == root.resolve() or loaded.workspace_absolute == root


def test_second_install_avoids_ports_and_disables_imessage(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_profile_yaml(home / ".mineru", "first")
    root = tmp_path / "second"
    root.mkdir()
    result = create_profile(
        _spec("kestrel"),
        workspace_root=root,
        profiles_base_dir=root / "profiles",
        census_home=home,
        port_free_probe=lambda port: True,
    )
    data = yaml.safe_load(result.profile_yaml_path.read_text(encoding="utf-8"))
    assert data["webapp_port"] != 5195 and data["browser_port"] != 9471
    assert data["imessage_enabled"] is False
    assert result.other_install_roots == ((home / ".mineru").resolve(),)


def test_later_profile_in_same_root_keeps_its_own_dir(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    kwargs = dict(workspace_root=root, profiles_base_dir=root / "profiles", census_home=tmp_path / "h", port_free_probe=lambda port: True)
    first = create_profile(_spec("wren"), **kwargs)
    second_spec = dataclasses.replace(_spec("finch"), new_human=None)
    second = create_profile(second_spec, **kwargs)
    first_ports = yaml.safe_load(first.profile_yaml_path.read_text(encoding="utf-8"))
    data = yaml.safe_load(second.profile_yaml_path.read_text(encoding="utf-8"))
    assert data["workspace_absolute"] == str(second.profile_root)
    assert "runtime_root" not in data
    assert data["webapp_port"] != first_ports["webapp_port"]
    assert data["browser_port"] != first_ports["browser_port"]


def test_engine_link_created_once(tmp_path: Path) -> None:
    engine_dir = tmp_path / "engine-src"
    engine_dir.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    assert ensure_engine_link(root, engine_dir=engine_dir) is not None
    assert os.readlink(root / "engine") == str(engine_dir)
    assert ensure_engine_link(root, engine_dir=tmp_path / "other") is None
    assert os.readlink(root / "engine") == str(engine_dir)


# --- cron plists and the setup checklist ----------------------------------------


def test_cron_plist_carries_install_keys() -> None:
    profile = dataclasses.replace(
        seed_profile(browser_port=9610, claude_config_dir="/opt/cc"), google_account="c@example.test"
    )
    cron = load_cron_config(profile)
    env = plistlib.loads(render_plist(get_job(cron, "morning-brief"), profile).encode())["EnvironmentVariables"]
    assert env["MINERU_BROWSER_PORT"] == "9610"
    assert env["MINERU_BROWSER_PID_FILE"].endswith("/cache/browser-server.pid")
    assert env["GOG_ACCOUNT"] == "c@example.test"
    assert env["CLAUDE_CONFIG_DIR"] == "/opt/cc"


def test_setup_checklist_uses_profile_account(tmp_path: Path) -> None:
    (tmp_path / "profile.yaml").write_text("keychain_account: kestrel\n", encoding="utf-8")
    assert _keychain_account_for_profile(tmp_path) == "kestrel"
    assert _keychain_account_for_profile(tmp_path / "missing") == "mineru"
