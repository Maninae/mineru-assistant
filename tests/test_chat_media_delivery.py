#!/usr/bin/env python3
"""Outbound media (Phase 3 sections 7-10): push for standalone `media` events, the retention
thread, and the shell CSP's blob:/media-src change. Sending a photo: `test_outbound_webchat_surface.py`.

Run: python3 -m pytest tests/test_chat_media_delivery.py -q
"""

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
from test_chat_media_helpers import make_png  # noqa: E402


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
