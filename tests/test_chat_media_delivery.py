#!/usr/bin/env python3
"""Outbound media (Phase 3 sections 7-10): push for standalone `media` events, the retention
thread, the shell CSP's blob:/media-src change, and deliver-output.py's web chat photo arm.

Run: python3 -m pytest tests/test_chat_media_delivery.py -q
"""

import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

import chat_media_retention  # noqa: E402
import chat_presence  # noqa: E402
import chat_push_notifier  # noqa: E402
import http_helpers  # noqa: E402
from lib import chat_event_log, chat_media_store  # noqa: E402
from test_chat_media_helpers import make_jpeg_header, make_png  # noqa: E402

MODULE_PATH = Path(__file__).resolve().parent.parent / "scripts" / "deliver-output.py"
spec = importlib.util.spec_from_file_location("deliver_output_media", MODULE_PATH)
deliver_output = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deliver_output)


@pytest.fixture
def chat_dir(tmp_path):
    directory = tmp_path / "chat"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    return directory


# --- push ---------------------------------------------------------------------

def make_notifier(present=False):
    presence = chat_presence.ChatPresenceTracker()
    if present:
        presence.record("client_0001", True)
    sent = []
    notifier = chat_push_notifier.ChatPushNotifier(Path("/nonexistent"), presence, "Title",
                                                   send_push=lambda title, body: sent.append(body) or True)
    return notifier, sent


@pytest.mark.parametrize("event,expected", [
    ({"type": "media", "body": "**Run** done [log](x)", "meta": {"kind": "photo"}}, "Run done log"),
    ({"type": "media", "meta": {"kind": "photo"}}, "Sent a photo"),
    ({"type": "media", "body": "   ", "meta": {"kind": "video"}}, "Sent a video"),
    ({"type": "media", "body": "x" * 500, "meta": {"kind": "photo"}}, "x" * 139 + "\u2026"),
])
def test_standalone_media_pushes(event, expected):
    notifier, sent = make_notifier()
    notifier.observe(event)
    assert sent == [expected]


def test_media_push_skipped_when_present_or_in_a_turn():
    notifier, sent = make_notifier(present=True)
    notifier.observe({"type": "media", "meta": {"kind": "photo"}})
    notifier, sent_in_turn = make_notifier()
    notifier.observe({"type": "media", "turn_id": "t1", "meta": {"kind": "photo"}})
    assert sent == [] and sent_in_turn == []


def test_media_event_from_store_pushes_through_the_follower(chat_dir, tmp_path):
    notifier, sent = make_notifier()
    notifier.chat_dir = chat_dir
    chat_event_log.append_event(chat_dir, "notice", "webchat", meta={"lock": "unlocked"})
    notifier.start_following_from_end()   # history never pushes
    source = tmp_path / "shot.png"
    source.write_bytes(make_png())
    chat_media_store.store_outbound_media(chat_dir, source, None)
    notifier.poll_once()
    assert sent == ["Sent a photo"]


# --- retention thread ---------------------------------------------------------

def test_retention_sweeps_at_start(chat_dir):
    chat_media_store.ensure_media_dir(chat_dir)
    stale = chat_media_store.temp_dir_of(chat_dir) / "old.part"
    stale.write_bytes(b"x")
    then = time.time() - 7200
    os.utime(str(stale), (then, then))
    retention = chat_media_retention.start_media_retention(chat_dir)
    try:
        deadline = time.time() + 5
        while stale.exists() and time.time() < deadline:
            time.sleep(0.02)
    finally:
        retention.stop()
    assert not stale.exists()
    assert chat_media_retention.start_media_retention(None) is None


def test_retention_survives_a_failing_sweep(chat_dir):
    retention = chat_media_retention.MediaRetentionThread(chat_dir)
    with mock.patch.object(chat_media_store, "sweep_media", side_effect=OSError("boom")):
        assert retention.sweep_once() is None


# --- CSP (contract #4) ----------------------------------------------------------

def test_shell_csp_allows_blob_previews_and_nothing_wider():
    directives = dict(part.strip().split(" ", 1) for part in http_helpers.DEFAULT_CSP.split(";"))
    assert directives["img-src"] == "'self' data: blob:"
    assert directives["media-src"] == "'self' blob:"
    assert directives["script-src"] == "'self'" and directives["connect-src"] == "'self'"
    assert directives["default-src"] == "'self'" and directives["object-src"] == "'none'"


# --- deliver-output.py web chat arm -------------------------------------------

def write_landline_config(workspace: Path, config) -> None:
    workspace.mkdir(exist_ok=True)
    (workspace / "landline.json").write_text(json.dumps(config))


def media_events(chat_dir: Path):
    return [event for event in chat_event_log.iter_log_events(chat_dir / chat_event_log.LOG_FILENAME)
            if event["type"] == "media"]


def test_webchat_arm_stores_the_photo(tmp_path, chat_dir, capsys):
    workspace = tmp_path / "ws"
    write_landline_config(workspace, {"transports": ["telegram", "webchat"], "webchat": {"state_dir": str(chat_dir)}})
    photo = tmp_path / "shot.jpg"
    photo.write_bytes(make_jpeg_header())
    assert deliver_output.deliver_photo_to_webchat(str(photo), "caption", workspace) is True
    [event] = media_events(chat_dir)
    assert (event["origin"], event["body"], event["meta"]["mime"]) == ("delivery", "caption", "image/jpeg")


@pytest.mark.parametrize("config", [
    {"transports": ["telegram"], "webchat": {"state_dir": "ABS"}},
    {"transports": ["webchat"], "webchat": {"state_dir": "relative/chat"}},
    {"transports": ["webchat"]},
    {"transports": "webchat", "webchat": {"state_dir": "ABS"}},
])
def test_webchat_arm_disabled_configs(tmp_path, chat_dir, config):
    workspace = tmp_path / "ws"
    if config.get("webchat", {}).get("state_dir") == "ABS":
        config["webchat"]["state_dir"] = str(chat_dir)
    write_landline_config(workspace, config)
    photo = tmp_path / "shot.png"
    photo.write_bytes(make_png())
    assert deliver_output.deliver_photo_to_webchat(str(photo), None, workspace) is False
    assert media_events(chat_dir) == []


def test_webchat_arm_never_creates_or_trusts_an_unsafe_dir(tmp_path, capsys):
    workspace = tmp_path / "ws"
    missing = tmp_path / "missing-chat"
    write_landline_config(workspace, {"transports": ["webchat"], "webchat": {"state_dir": str(missing)}})
    photo = tmp_path / "shot.png"
    photo.write_bytes(make_png())
    assert deliver_output.deliver_photo_to_webchat(str(photo), None, workspace) is False
    assert not missing.exists()
    loose = tmp_path / "loose"
    loose.mkdir(mode=0o755)
    os.chmod(loose, 0o755)
    write_landline_config(workspace, {"transports": ["webchat"], "webchat": {"state_dir": str(loose)}})
    assert deliver_output.deliver_photo_to_webchat(str(photo), None, workspace) is False
    (workspace / "landline.json").write_text("{not json")
    assert deliver_output.deliver_photo_to_webchat(str(photo), None, workspace) is False
    stderr = capsys.readouterr().err
    assert "FileNotFoundError" in stderr and "PermissionError" in stderr and str(tmp_path) not in stderr


def test_photo_main_runs_the_webchat_arm_even_when_telegram_fails(tmp_path, monkeypatch):
    photo = tmp_path / "shot.png"
    photo.write_bytes(make_png())
    monkeypatch.setattr(sys, "argv", ["deliver-output.py", "--photo", str(photo), "--caption", "c"])
    calls = []
    with mock.patch.object(deliver_output, "load_telegram_config", return_value=("t", "1")), \
            mock.patch.object(deliver_output, "send_telegram_photo", return_value=False), \
            mock.patch.object(deliver_output, "deliver_photo_to_webchat", side_effect=lambda *a: calls.append(a) or True):
        with pytest.raises(SystemExit) as exited:
            deliver_output.main()
    assert exited.value.code == 1 and calls == [(str(photo), "c")]


def test_photo_main_runs_the_webchat_arm_when_the_telegram_config_cannot_load(tmp_path, monkeypatch):
    photo = tmp_path / "shot.png"
    photo.write_bytes(make_png())
    monkeypatch.setattr(sys, "argv", ["deliver-output.py", "--photo", str(photo)])
    calls = []
    with mock.patch.object(deliver_output, "load_telegram_config", side_effect=SystemExit(1)), \
            mock.patch.object(deliver_output, "send_telegram_photo") as telegram, \
            mock.patch.object(deliver_output, "deliver_photo_to_webchat", side_effect=lambda *a: calls.append(a) or True):
        with pytest.raises(SystemExit) as exited:
            deliver_output.main()
    assert exited.value.code == 1 and calls == [(str(photo), None)]
    telegram.assert_not_called()


def test_photo_main_succeeds_with_both_arms_when_telegram_works(tmp_path, monkeypatch):
    photo = tmp_path / "shot.png"
    photo.write_bytes(make_png())
    monkeypatch.setattr(sys, "argv", ["deliver-output.py", "--photo", str(photo)])
    calls = []
    with mock.patch.object(deliver_output, "load_telegram_config", return_value=("t", "1")), \
            mock.patch.object(deliver_output, "send_telegram_photo", return_value=True), \
            mock.patch.object(deliver_output, "deliver_photo_to_webchat", side_effect=lambda *a: calls.append(a) or True):
        deliver_output.main()
    assert calls == [(str(photo), None)]
