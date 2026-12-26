#!/usr/bin/env python3
"""Server-side readers of the event log tolerate events mirrored from Telegram (origin `telegram`).

Covers: the push notifier never pushes for a telegram-origin event (bubble, standalone media,
or a web `turn_end` sharing a mirrored bubble's turn id); the idempotency seed never treats a
telegram-origin `user_msg`, ack or delivery marker as a web one, even a forged one carrying
web-only meta; send / duplicate / ack / undelivered behaviour is unchanged with mirrored
events interleaved in the log.

Run: python3 -m pytest tests/test_chat_mirror_readers.py -q
"""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

import chat_presence  # noqa: E402
import chat_push_notifier  # noqa: E402
from chat_idempotency import ChatIdempotencyLedger, scan_log_for_seed  # noqa: E402
from lib import chat_event_log  # noqa: E402
from test_chat_endpoints import ChatHttpTestBase  # noqa: E402


@pytest.fixture
def chat_dir(tmp_path):
    directory = tmp_path / "chat"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    return directory


def make_notifier():
    sent = []
    notifier = chat_push_notifier.ChatPushNotifier(Path("/nonexistent"), chat_presence.ChatPresenceTracker(),
                                                   "Title", send_push=lambda title, body: sent.append(body) or True)
    return notifier, sent


def test_telegram_bubble_then_web_turn_end_does_not_push_telegram_text():
    notifier, sent = make_notifier()
    notifier.observe({"type": "bubble_final", "origin": "telegram", "turn_id": "turn_a", "body": "mirrored reply"})
    notifier.observe({"type": "turn_end", "origin": "webchat", "turn_id": "turn_a"})
    assert sent == []


def test_telegram_turn_end_never_pushes():
    notifier, sent = make_notifier()
    notifier.observe({"type": "bubble_final", "origin": "webchat", "turn_id": "turn_b", "body": "web reply"})
    notifier.observe({"type": "turn_end", "origin": "telegram", "turn_id": "turn_b"})
    assert sent == []
    notifier.observe({"type": "turn_end", "origin": "webchat", "turn_id": "turn_b"})
    assert sent == ["web reply"]


def test_telegram_standalone_media_never_pushes():
    notifier, sent = make_notifier()
    notifier.observe({"type": "media", "origin": "telegram", "turn_id": None, "meta": {"kind": "photo"}})
    notifier.observe({"type": "media", "origin": "delivery", "turn_id": None, "meta": {"kind": "photo"}})
    assert sent == ["Sent a photo"]


def test_web_turns_still_push_with_mirrored_events_interleaved():
    notifier, sent = make_notifier()
    notifier.observe({"type": "bubble_final", "origin": "webchat", "turn_id": "turn_c", "body": "first"})
    notifier.observe({"type": "bubble_final", "origin": "telegram", "turn_id": "turn_c", "body": "mirrored"})
    notifier.observe({"type": "turn_end", "origin": "webchat", "turn_id": "turn_c"})
    assert sent == ["first"]


def append(chat_dir, event_type, origin, body=None, meta=None, turn_id=None):
    return chat_event_log.append_event(chat_dir, event_type, origin, body=body, meta=meta, turn_id=turn_id)


def test_seed_ignores_telegram_user_msgs_even_with_forged_web_meta(chat_dir):
    append(chat_dir, "user_msg", "telegram", body="from the phone", meta={"mirror_id": "tg-100"})
    append(chat_dir, "user_msg", "telegram", body="forged", meta={"mirror_id": "tg-101", "client_msg_id": "forged_id_01"})
    web = append(chat_dir, "user_msg", "webchat", body="from the web", meta={"client_msg_id": "web_msg_0001"})
    scan = scan_log_for_seed(chat_dir)
    assert [entry[0] for entry in scan.recent_user_msgs] == ["web_msg_0001"]
    assert scan.user_msg_ids == {"web_msg_0001"}
    ledger = ChatIdempotencyLedger()
    ledger.seed_from_scan(scan)
    assert ledger.get("forged_id_01") is None
    assert ledger.get("web_msg_0001")["seq"] == web["seq"]


def test_seed_ignores_telegram_acks_and_markers(chat_dir):
    append(chat_dir, "user_msg", "webchat", body="hello", meta={"client_msg_id": "web_msg_0002"})
    append(chat_dir, "notice", "webchat", meta={"undelivered": "web_msg_0002"})
    append(chat_dir, "notice", "telegram", meta={"delivered": "web_msg_0002"})
    append(chat_dir, "ack", "telegram", meta={"client_msg_ids": ["web_msg_0002"], "state": "received"})
    scan = scan_log_for_seed(chat_dir)
    assert "web_msg_0002" not in scan.acked_ids
    assert scan.latest_marker["web_msg_0002"] == "undelivered"
    ledger = ChatIdempotencyLedger()
    ledger.seed_from_scan(scan)
    entry = ledger.get("web_msg_0002")
    assert entry["spooled"] is False and entry["marker_open"] is True


def test_seed_spool_only_ids_ignore_telegram_acks(chat_dir):
    append(chat_dir, "ack", "telegram", meta={"client_msg_ids": ["pause_id_0001"]})
    append(chat_dir, "ack", "webchat", meta={"client_msg_ids": ["pause_id_0002"]})
    assert scan_log_for_seed(chat_dir).spool_only_ids == ["pause_id_0002"]


class MirroredLogSendTests(ChatHttpTestBase):
    """Send, duplicate and seeded retry behave exactly as before with mirrored events in the log."""

    def mirror_some_traffic(self):
        append(self.chat_dir, "user_msg", "telegram", body="phone text", meta={"mirror_id": "tg-1"})
        append(self.chat_dir, "bubble_final", "telegram", body="phone reply", turn_id="t-tg")
        append(self.chat_dir, "status", "telegram", meta={"lines": ["Read"]}, turn_id="t-tg")
        append(self.chat_dir, "notice", "telegram", body="a notice", meta={"level": "info"})

    def test_send_and_duplicate_with_mirrored_events(self):
        self.publish_lock_state("unlocked")
        self.mirror_some_traffic()
        self.assertEqual(self.send("web_msg_1001", text="web text")[0], 200)
        self.mirror_some_traffic()
        status, _, body = self.send("web_msg_1001", text="web text")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["duplicate"])
        web_msgs = [event for event in self.user_msg_events() if event["origin"] == "webchat"]
        self.assertEqual(len(web_msgs), 1)
        self.assertEqual(len(self.spool_files()), 1)

    def test_seeded_ledger_after_restart_ignores_mirrored_events(self):
        self.publish_lock_state("unlocked")
        self.mirror_some_traffic()
        self.assertEqual(self.send("web_msg_1002", text="web text")[0], 200)
        self.mirror_some_traffic()
        import chat_endpoints
        chat_endpoints.LEDGER.clear()
        status, _, body = self.send("web_msg_1002", text="web text")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["duplicate"])
        self.assertEqual(len(chat_endpoints.LEDGER.entries), 1)
