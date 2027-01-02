"""`bin/outbound`: atomic writes through a symlink, overrides, and the last-surface guard."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from lib.outbound import toggle_cli
from lib.outbound.routing import Routing, read_routing
from lib.outbound.surface import SurfaceUnavailable
from outbound_fakes import ScriptedSurface, scripted_surfaces

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("MINERU_HOME", str(tmp_path))
    with scripted_surfaces(telegram=ScriptedSurface(None), webchat=ScriptedSurface(None)):
        yield tmp_path


def config_of(home):
    return json.loads((home / "config" / "outbound.json").read_text())


def test_off_and_on_write_the_file_and_print_the_state(home, capsys):
    assert toggle_cli.main(["off", "telegram"]) == 0
    assert config_of(home) == {"surfaces": {"telegram": False, "webchat": True}, "sources": {}}
    assert "telegram  off" in capsys.readouterr().out
    assert toggle_cli.main(["on", "telegram"]) == 0
    assert config_of(home)["surfaces"]["telegram"] is True


def test_the_last_surface_needs_force(home, capsys):
    toggle_cli.main(["off", "telegram"])
    assert toggle_cli.main(["off", "webchat"]) == 1
    assert config_of(home)["surfaces"]["webchat"] is True and "Refused" in capsys.readouterr().err
    assert toggle_cli.main(["off", "webchat", "--source", "job"]) == 1
    assert toggle_cli.main(["off", "webchat", "--force"]) == 0
    assert config_of(home)["surfaces"] == {"telegram": False, "webchat": False}


def test_a_surface_that_is_not_set_up_does_not_count_as_one_left(home):
    missing = ScriptedSurface(None)
    missing.check_available = lambda workspace: (_ for _ in ()).throw(SurfaceUnavailable("not enabled"))
    with scripted_surfaces(telegram=ScriptedSurface(None), webchat=missing):
        assert toggle_cli.main(["off", "telegram"]) == 1


def test_a_general_switch_cannot_strand_an_overridden_source(home):
    toggle_cli.main(["off", "telegram", "--source", "job"])
    assert toggle_cli.main(["off", "webchat"]) == 1


def test_an_override_matching_the_general_switch_is_dropped(home):
    toggle_cli.main(["off", "telegram", "--source", "job"])
    assert config_of(home)["sources"] == {"job": {"telegram": False}}
    toggle_cli.main(["on", "telegram", "--source", "job"])
    assert config_of(home)["sources"] == {}


def test_the_write_goes_through_the_link_and_keeps_the_mode(home):
    target = home / "profile.json"
    target.write_text('{"surfaces": {"pager": true}}')
    os.chmod(target, 0o600)
    (home / "config").mkdir()
    link = home / "config" / "outbound.json"
    link.symlink_to(target)
    toggle_cli.main(["off", "telegram"])
    assert link.is_symlink() and json.loads(target.read_text())["surfaces"] == {
        "telegram": False, "webchat": True, "pager": True}
    assert target.stat().st_mode & 0o777 == 0o600
    assert sorted(path.name for path in home.iterdir()) == ["config", "profile.json"]


def test_an_unusable_file_is_reported_and_never_overwritten(home, capsys):
    (home / "config").mkdir()
    (home / "config" / "outbound.json").write_text("{oops")
    assert toggle_cli.main(["off", "telegram"]) == 1 and toggle_cli.main(["status"]) == 1
    assert (home / "config" / "outbound.json").read_text() == "{oops"
    assert "every surface is ON" in capsys.readouterr().err


def test_override_precedence():
    routing = Routing({"telegram": False}, {
        "morning-*": {"telegram": True}, "morning-2026-*": {"telegram": False}, "morning-2026-01-02": {"webchat": False}})
    assert routing.is_on("telegram") is False and routing.is_on("webchat", "other") is True
    assert routing.is_on("telegram", "morning-2027-01-01") is True    # a pattern beats the general switch
    assert routing.is_on("telegram", "morning-2026-01-02") is False   # the longer pattern wins
    assert routing.is_on("webchat", "morning-2026-01-02") is False    # the exact name applies per surface


def test_the_command_runs_under_the_system_python_and_the_example_parses(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "outbound.json").write_text(
        (REPO_ROOT / "engine" / "config" / "outbound.example.json").read_text())
    assert read_routing(tmp_path).is_on("telegram", "example-job") is False
    link = tmp_path / "outbound"
    link.symlink_to(REPO_ROOT / "bin" / "outbound")
    environment = dict(os.environ, MINERU_HOME=str(tmp_path), MINERU_KEYCHAIN_ACCOUNT="no-such-account-for-tests")
    done = subprocess.run([str(link), "status"], env=environment, capture_output=True, text=True, timeout=60)
    if sys.platform == "darwin":
        assert done.returncode == 0 and "only for 'example-job': telegram off" in done.stdout, done.stderr


def test_is_on_answers_with_its_exit_code(home, capsys):
    assert toggle_cli.main(["is-on", "telegram"]) == 0
    toggle_cli.main(["off", "telegram", "--source", "job"])
    capsys.readouterr()
    assert toggle_cli.main(["is-on", "telegram", "--source", "job"]) == 3
    assert toggle_cli.main(["is-on", "telegram"]) == 0
    assert capsys.readouterr().out == ""
