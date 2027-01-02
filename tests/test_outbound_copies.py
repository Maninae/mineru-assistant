"""Copies of messages a sender already put on Telegram: the daemon watchdog and `mineru telegram photo`."""

import json
import os
import plistlib
import re
import subprocess

import pytest

from outbound_fakes import chat_events, enable_webchat
from outbound_request_capture import REPO_ROOT
from test_chat_media_helpers import make_png

COPY_SCRIPT = REPO_ROOT / "scripts" / "outbound_copy.py"
WATCHDOG_TEMPLATE = REPO_ROOT / "engine" / "launchd" / "LABEL_PREFIX.daemon-watchdog.plist.template"
ALERT = "[watchdog] daemon_x was *not* loaded."


def watchdog_copy_arguments():
    """The arguments the shipped launchd job passes, as watchdog.sh splits them (on spaces)."""
    template = re.sub(r"\{\{[#/][^}]*\}\}", "", WATCHDOG_TEMPLATE.read_text())
    environment = plistlib.loads(template.replace("{{MINERU_HOME}}", "/root-of-install").encode())["EnvironmentVariables"]
    python, script, *arguments = environment["LANDLINE_ALERT_COPY_COMMAND"].split(" ")
    assert (python, script) == ("/usr/bin/python3", "/root-of-install/scripts/outbound_copy.py")
    return arguments


def run_copy(home, arguments, stdin="", **extra_env):
    # No PATH: a Keychain lookup (a Telegram send) could not even start.
    environment = {"HOME": str(home), "MINERU_HOME": str(home), "PATH": "/nonexistent", "MINERU_KEYCHAIN_ACCOUNT": "mineru",
                   "PYTHONDONTWRITEBYTECODE": "1", **extra_env}
    return subprocess.run(["/usr/bin/python3", str(COPY_SCRIPT), *arguments], input=stdin, env=environment,
                          capture_output=True, text=True, timeout=30)


@pytest.mark.parametrize("delivered,push", [("1", False), ("0", True)])
def test_the_shipped_watchdog_job_copies_each_alert(tmp_path, delivered, push):
    chat_dir = enable_webchat(tmp_path)
    completed = run_copy(tmp_path, watchdog_copy_arguments(), ALERT, LANDLINE_ALERT_DELIVERED=delivered)
    assert (completed.returncode, completed.stdout, completed.stderr) == (0, "", "")
    [event] = chat_events(chat_dir)
    assert event["type"] == "delivery" and event["meta"] == {"source": "daemon-watchdog", "push": push}
    assert event["body"] == "\\[watchdog\\] daemon_x was \\*not\\* loaded."


@pytest.mark.parametrize("web_chat_set_up", [True, False])
def test_nothing_to_copy_to_is_quiet(tmp_path, web_chat_set_up):
    if web_chat_set_up:
        chat_dir = enable_webchat(tmp_path)
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "outbound.json").write_text('{"sources": {"daemon-watchdog": {"webchat": false}}}')
    completed = run_copy(tmp_path, watchdog_copy_arguments(), ALERT)
    assert (completed.returncode, completed.stderr) == (0, "")
    assert not web_chat_set_up or chat_events(chat_dir) == []


def test_a_failed_copy_names_only_the_error_class(tmp_path):
    (tmp_path / "landline.json").write_text("not json")
    completed = run_copy(tmp_path, watchdog_copy_arguments(), ALERT)
    assert completed.returncode == 1 and "webchat failed: JSONDecodeError" in completed.stderr
    assert "daemon_x" not in completed.stderr


def test_a_photo_copy_converts_its_caption_and_does_not_ping(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    (tmp_path / "p.png").write_bytes(make_png())
    completed = run_copy(tmp_path, ["--already-on", "telegram", "--source", "s", f"--photo={tmp_path / 'p.png'}",
                                    "--caption=-<b>Done</b>", "--format", "html"])
    assert completed.returncode == 0, completed.stderr
    [event] = chat_events(chat_dir)
    assert (event["type"], event["body"], event["meta"]["push"]) == ("media", "\\-**Done**", False)


# --- the verb's wrapper --------------------------------------------------------------

@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A workspace whose commands are this checkout's, as an install links them."""
    for folder in ("bin", "scripts"):
        (tmp_path / folder).symlink_to(REPO_ROOT / folder)
    (tmp_path / "config").mkdir()
    monkeypatch.setenv("MINERU_HOME", str(tmp_path))
    monkeypatch.setenv("MINERU_KEYCHAIN_ACCOUNT", "mineru")
    return tmp_path


@pytest.mark.parametrize("config,off", [
    (None, False), ("{broken", False), ({"surfaces": {"telegram": False}}, True),
    ({"sources": {"mineru-telegram-photo": {"telegram": False}}}, True), ({"sources": {"x": {"telegram": False}}}, False)])
def test_the_wrapper_reads_the_owners_switch(workspace, config, off):
    from mineru_cli.wrappers.outbound import telegram_is_off
    if config is not None:
        (workspace / "config" / "outbound.json").write_text(config if isinstance(config, str) else json.dumps(config))
    assert telegram_is_off("mineru-telegram-photo") is off


def test_a_missing_command_never_blocks_a_send(tmp_path, monkeypatch):
    from mineru_cli.wrappers.outbound import telegram_is_off
    monkeypatch.setenv("MINERU_HOME", str(tmp_path))
    assert telegram_is_off("x") is False


def test_the_wrapper_copies_the_photo(workspace):
    from mineru_cli.wrappers.outbound import copy_photo_to_other_surfaces
    chat_dir = enable_webchat(workspace)
    (workspace / "p.png").write_bytes(make_png())
    assert copy_photo_to_other_surfaces(workspace / "p.png", "a *b*", "plain", "mineru-telegram-photo")
    [event] = chat_events(chat_dir)
    assert event["body"] == "a \\*b\\*" and event["meta"]["source"] == "mineru-telegram-photo"
    assert os.environ["MINERU_HOME"] == str(workspace)
