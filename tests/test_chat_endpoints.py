#!/usr/bin/env python3
"""HTTP tests for the web chat routes (contract #19) against the real dispatcher.

`ChatHttpTestBase` runs test_http_security's real ThreadingHttpServer, then turns
the passphrase gate ON (cached flag; the Keychain is never touched), mints a real
remember-device token for the cookie, and points the chat routes at a private
tempdir. test_chat_stream.py reuses it.

Covers: gate-off 404s (identical to an unknown route, even for a bad content
type), the locked 401, POST guards (content type, Origin required, OPTIONS),
Sec-Fetch-Site refusal, no-store everywhere, send (event then spool, seq),
idempotency (in process, seeded from the log, retry after a failed spool),
caps, rate limits, pause/unlock spooling without events, the passphrase never
in logs or the event log, events paging and tail, presence.

Run: python3 -m pytest tests/test_chat_endpoints.py -q
"""

import json
import logging
import os
import stat
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_http_security import _HttpTestCaseBase  # noqa: E402

import chat_endpoints  # noqa: E402
import chat_log_head  # noqa: E402
import chat_presence  # noqa: E402
import chat_spool  # noqa: E402
import request_log_guard  # noqa: E402
import unlock_gate  # noqa: E402
from lib import chat_event_log  # noqa: E402

SECRET_TEXT = "ZZCHAT-private-words-7731"
SECRET_PASSPHRASE = "ZZPASS-never-logged-4410"


class ChatHttpTestBase(_HttpTestCaseBase):
    """Real server, gate ON with a valid cookie, chat dir in a tempdir."""

    def setUp(self):
        super().setUp()
        unlock_gate.GATE_ENABLED_CACHE = True
        self.cookie = "%s=%s" % (unlock_gate.UNLOCK_COOKIE_NAME, unlock_gate.mint_and_store_token())
        self.chat_tmp = tempfile.TemporaryDirectory(prefix="chat-tests-")
        self.chat_dir = Path(self.chat_tmp.name) / "chat"
        self.chat_dir.mkdir(mode=0o700)
        os.chmod(self.chat_dir, 0o700)
        patcher = mock.patch.object(chat_endpoints, "CHAT_DIR", self.chat_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        chat_endpoints.LEDGER.clear()
        for spool_only_ledger in chat_endpoints.SPOOL_ONLY_LEDGERS.values():
            spool_only_ledger.clear()
        chat_log_head.HEADS.clear()
        for limiter in (chat_endpoints.SEND_LIMITER, chat_endpoints.UNLOCK_LIMITER, chat_endpoints.PRESENCE_LIMITER):
            limiter.reset()
        chat_presence.PRESENCE.clear()
        request_log_guard.ANONYMOUS_LOG_BUDGET.reset()   # a previous test's cookie-less flood must not mute this one
        self.log_lines = []
        self.install_log_capture()

    def tearDown(self):
        unlock_gate.GATE_ENABLED_CACHE = None
        super().tearDown()
        self.chat_tmp.cleanup()

    def install_log_capture(self):
        lines = self.log_lines

        class ListHandler(logging.Handler):
            def emit(self, record):
                lines.append(record.getMessage())

        handler = ListHandler()
        root_logger = logging.getLogger()
        previous_level = root_logger.level
        root_logger.addHandler(handler)
        root_logger.setLevel(logging.DEBUG)
        self.addCleanup(root_logger.removeHandler, handler)
        self.addCleanup(root_logger.setLevel, previous_level)

    def origin(self):
        return "http://127.0.0.1:%d" % self.fx.port

    def post(self, path, payload=None, raw_body=None, headers=None, cookie=True):
        body = raw_body if raw_body is not None else json.dumps(payload).encode("utf-8")
        merged = {"Content-Type": "application/json", "Origin": self.origin()}
        if cookie:
            merged["Cookie"] = self.cookie
        merged.update(headers or {})
        return self.fx.request("POST", path, body=body, extra_headers=merged)

    def get(self, path, headers=None, cookie=True):
        merged = {"Cookie": self.cookie} if cookie else {}
        merged.update(headers or {})
        return self.fx.request("GET", path, extra_headers=merged)

    def send(self, client_msg_id, text="hello there", **kwargs):
        return self.post("/api/chat/send", {"client_msg_id": client_msg_id, "text": text}, **kwargs)

    def log_events(self):
        return list(chat_event_log.iter_log_events(self.chat_dir / chat_event_log.LOG_FILENAME))

    def publish_lock_state(self, lock_state):
        """What the daemon does at start and on every change: a notice carrying meta.lock."""
        return chat_event_log.append_event(self.chat_dir, "notice", "webchat", meta={"lock": lock_state})["seq"]

    def user_msg_events(self):
        return [event for event in self.log_events() if event["type"] == "user_msg"]

    def spool_files(self):
        inbound = self.chat_dir / "inbound"
        return sorted(inbound.glob("*.json")) if inbound.exists() else []


CHAT_ROUTES = [
    ("POST", "/api/chat/send"),
    ("POST", "/api/chat/pause"),
    ("POST", "/api/chat/unlock"),
    ("POST", "/api/chat/presence"),
    ("GET", "/api/chat/events?tail=5"),
    ("GET", "/api/chat/stream"),
]


class GateTest(ChatHttpTestBase):
    def test_gate_off_every_route_is_the_unknown_route_404(self):
        unlock_gate.GATE_ENABLED_CACHE = False
        unknown_status, _, unknown_body = self.fx.request("GET", "/api/does-not-exist")
        for method, path in CHAT_ROUTES:
            for content_type in ("application/json", "text/plain"):
                status, headers, body = self.fx.request(
                    method, path, body=b"{}" if method == "POST" else None,
                    extra_headers={"Content-Type": content_type, "Origin": self.origin()})
                self.assertEqual((status, body), (unknown_status, unknown_body), path)
                self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.spool_files(), [])

    def test_gate_on_without_cookie_is_locked(self):
        for method, path in CHAT_ROUTES:
            status, headers, body = (self.post(path.split("?")[0], {}, cookie=False) if method == "POST"
                                     else self.get(path, cookie=False))
            self.assertEqual(status, 401, path)
            self.assertIn(b"locked", body)
            self.assertEqual(headers["Cache-Control"], "no-store")


class GateHtmlCacheTest(ChatHttpTestBase):
    """The lock screen is served at the requested URL, so no gate HTML may be cached (13D)."""

    def test_lock_screen_and_shell_are_no_store(self):
        status, headers, lock_body = self.fx.request("GET", "/lock", extra_headers={"Accept": "text/html"})
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        status, headers, body = self.fx.request("GET", "/", extra_headers={"Accept": "text/html"})
        self.assertEqual((status, body), (200, lock_body))   # locked: the lock page AT "/"
        self.assertEqual(headers["Cache-Control"], "no-store")
        status, headers, shell_body = self.get("/", headers={"Accept": "text/html"})
        self.assertNotEqual(shell_body, lock_body)
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))


class WriteGuardTest(ChatHttpTestBase):
    def test_text_plain_is_415(self):
        status, _, _ = self.post("/api/chat/send", {"client_msg_id": "abcdefgh", "text": "x"},
                                 headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)

    def test_missing_or_foreign_origin_is_403(self):
        for origin_headers in ({"Origin": "https://evil.example"},):
            status, _, _ = self.post("/api/chat/send", {"client_msg_id": "abcdefgh", "text": "x"},
                                     headers=origin_headers)
            self.assertEqual(status, 403)
        body = json.dumps({"client_msg_id": "abcdefgh", "text": "x"}).encode()
        status, _, _ = self.fx.request("POST", "/api/chat/send", body=body, extra_headers={
            "Content-Type": "application/json", "Cookie": self.cookie})
        self.assertEqual(status, 403)
        self.assertEqual(self.spool_files(), [])

    def test_options_is_405(self):
        status, _, _ = self.fx.request("OPTIONS", "/api/chat/send", extra_headers={"Cookie": self.cookie})
        self.assertEqual(status, 405)

    def test_cross_site_fetch_metadata_is_refused_on_gets(self):
        for site in ("cross-site", "same-site"):
            status, headers, _ = self.get("/api/chat/events?tail=1", headers={"Sec-Fetch-Site": site})
            self.assertEqual(status, 403)
            self.assertEqual(headers["Cache-Control"], "no-store")
            status, _, _ = self.get("/api/chat/stream", headers={"Sec-Fetch-Site": site})
            self.assertEqual(status, 403)
        for site in ("same-origin", "none"):
            status, _, _ = self.get("/api/chat/events?tail=1", headers={"Sec-Fetch-Site": site})
            self.assertEqual(status, 200)


class SendTest(ChatHttpTestBase):
    """Sends with the daemon's lock state published as unlocked (seq 1), as in normal operation."""

    def setUp(self):
        super().setUp()
        self.publish_lock_state("unlocked")

    def test_send_appends_event_then_spools_with_its_seq(self):
        status, headers, body = self.send("msg_00000001", SECRET_TEXT)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        reply = json.loads(body)
        self.assertEqual(reply, {"ok": True, "seq": 2, "client_msg_id": "msg_00000001", "duplicate": False})
        [event] = self.user_msg_events()
        self.assertEqual((event["type"], event["origin"], event["body"]), ("user_msg", "webchat", SECRET_TEXT))
        self.assertEqual(event["meta"], {"client_msg_id": "msg_00000001"})
        [spool_file] = self.spool_files()
        self.assertTrue(spool_file.name.endswith("-msg_00000001.json"))
        self.assertEqual(stat.S_IMODE(os.stat(spool_file).st_mode), 0o600)
        record = json.loads(spool_file.read_text())
        self.assertEqual((record["kind"], record["text"], record["user_msg_seq"]), ("text", SECRET_TEXT, 2))
        self.assertFalse(any(SECRET_TEXT in line or "msg_00000001" in line for line in self.log_lines))

    def test_resend_is_a_duplicate_with_the_same_seq(self):
        self.send("msg_00000001")
        status, _, body = self.send("msg_00000001")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["duplicate"], True)
        self.assertEqual(json.loads(body)["seq"], 2)
        self.assertEqual(len(self.user_msg_events()), 1)
        self.assertEqual(len(self.spool_files()), 1)

    def append_user_msg(self, client_msg_id):
        return chat_event_log.append_event(self.chat_dir, "user_msg", "webchat", body="old",
                                           meta={"client_msg_id": client_msg_id})["seq"]

    def assert_seeded_duplicate(self, client_msg_id, seq):
        status, _, body = self.send(client_msg_id)
        self.assertEqual(json.loads(body), {"ok": True, "seq": seq, "client_msg_id": client_msg_id, "duplicate": True})

    def test_seeded_id_with_an_ack_is_a_duplicate(self):
        seq = self.append_user_msg("seeded_01")
        chat_event_log.append_event(self.chat_dir, "ack", "webchat", meta={"client_msg_ids": ["seeded_01"], "state": "received"})
        self.assert_seeded_duplicate("seeded_01", seq)
        self.assertEqual(self.spool_files(), [])

    def test_seeded_id_with_a_pending_spool_file_is_a_duplicate(self):
        seq = self.append_user_msg("seeded_02")
        chat_spool.write_spool_item(self.chat_dir, "text", "seeded_02", text="old", user_msg_seq=seq)
        self.assert_seeded_duplicate("seeded_02", seq)
        self.assertEqual(len(self.spool_files()), 1)

    def test_seeded_id_older_than_the_ephemeral_history_is_a_duplicate(self):
        seq = self.append_user_msg("seeded_03")
        chat_event_log.append_event(self.chat_dir, "turn_start", "webchat", turn_id="t" * 12)
        self.assert_seeded_duplicate("seeded_03", seq)

    def test_seeded_id_whose_spool_was_lost_is_respooled_on_retry(self):
        chat_event_log.append_event(self.chat_dir, "turn_start", "webchat", turn_id="t" * 12)
        seq = self.append_user_msg("seeded_04")   # appended, then the app died before spooling
        status, _, body = self.send("seeded_04", "old")
        self.assertEqual((status, json.loads(body)["seq"], json.loads(body)["duplicate"]), (200, seq, False))
        self.assertEqual([event["type"] for event in self.log_events()].count("user_msg"), 1)
        [spool_file] = self.spool_files()
        self.assertEqual(json.loads(spool_file.read_text())["user_msg_seq"], seq)

    def test_send_while_locked_is_423_and_writes_nothing(self):
        chat_event_log.append_event(self.chat_dir, "notice", "webchat", body="help", meta={"lock": "locked"})
        status, headers, body = self.send("msg_locked_01", SECRET_PASSPHRASE)
        self.assertEqual((status, json.loads(body)), (423, {"error": "session_locked"}))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual([event["type"] for event in self.log_events()], ["notice", "notice"])
        self.assertEqual(self.spool_files(), [])
        self.assertFalse(any(SECRET_PASSPHRASE in line for line in self.log_lines))
        # Pause and unlock still work while locked.
        self.assertEqual(self.post("/api/chat/pause", {"client_msg_id": "pause_lock1"})[0], 200)
        chat_event_log.append_event(self.chat_dir, "notice", "webchat", meta={"lock": "unlocked"})
        status, _, body = self.send("msg_locked_01", "now fine")
        self.assertEqual((status, json.loads(body)["seq"]), (200, 4))

    def test_resend_of_a_delivered_message_stays_a_duplicate_while_locked(self):
        self.send("msg_before_lock")
        chat_event_log.append_event(self.chat_dir, "notice", "webchat", body="help", meta={"lock": "locked"})
        status, _, body = self.send("msg_before_lock")
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, True))

    def test_trailing_newline_ids_are_refused(self):
        self.assertEqual(self.send("msg_00000001\n")[0], 400)
        self.assertEqual(self.post("/api/chat/presence", {"client_id": "device_01\n", "visible": True})[0], 400)
        self.assertEqual(self.post("/api/chat/pause", {"client_msg_id": "pause_0001\n"})[0], 400)
        self.assertEqual(self.spool_files(), [])

    def test_retry_after_a_failed_spool_reuses_the_seq(self):
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError("disk full")):
            status, _, _ = self.send("msg_retry_01")
        self.assertEqual(status, 500)
        status, _, body = self.send("msg_retry_01")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["seq"], 2)
        self.assertEqual(json.loads(body)["duplicate"], False)
        # One user_msg; the failed spool and the successful retry each add a body-less marker (contract section 15).
        self.assertEqual([(event["type"], event.get("body"), event.get("meta")) for event in self.log_events()[1:]],
                         [("user_msg", "hello there", {"client_msg_id": "msg_retry_01"}),
                          ("notice", None, {"undelivered": "msg_retry_01"}),
                          ("notice", None, {"delivered": "msg_retry_01"})])
        self.assertEqual(len(self.spool_files()), 1)

    def test_text_and_id_validation(self):
        for bad_payload in ({"client_msg_id": "short", "text": "x"},
                            {"client_msg_id": "abcdefgh", "text": ""},
                            {"client_msg_id": "abcdefgh", "text": "   \n "},
                            {"client_msg_id": "abcdefgh", "text": "a\x00b"},
                            {"client_msg_id": "abcdefgh", "text": "x" * 8001},
                            {"client_msg_id": "abcdefgh", "text": 5},
                            {"client_msg_id": "abcdefgh"}):
            status, _, _ = self.post("/api/chat/send", bad_payload)
            self.assertEqual(status, 400, bad_payload.get("text", "")[:20] if isinstance(bad_payload.get("text"), str) else bad_payload)
        status, _, _ = self.post("/api/chat/send", raw_body=b"not json")
        self.assertEqual(status, 400)
        status, _, _ = self.send("abcdefgh", "x" * 8000)
        self.assertEqual(status, 200)

    def test_body_over_16_kib_is_413(self):
        status, _, _ = self.post("/api/chat/send", raw_body=b"{" + b" " * (16 * 1024) + b"}")
        self.assertEqual(status, 413)

    def test_send_and_pause_share_30_per_minute(self):
        for index in range(29):
            self.assertEqual(self.send("msg_%08d" % index)[0], 200)
        self.assertEqual(self.post("/api/chat/pause", {"client_msg_id": "pause_001"})[0], 200)
        status, headers, _ = self.send("msg_overflow")
        self.assertEqual(status, 429)
        self.assertGreaterEqual(int(headers["Retry-After"]), 1)


class PauseAndUnlockTest(ChatHttpTestBase):
    def test_pause_spools_without_an_event(self):
        status, _, body = self.post("/api/chat/pause", {"client_msg_id": "pause_001"})
        self.assertEqual((status, json.loads(body)["ok"]), (200, True))
        [spool_file] = self.spool_files()
        self.assertEqual(json.loads(spool_file.read_text())["kind"], "pause")
        self.assertEqual(self.log_events(), [])
        self.assertTrue(json.loads(self.post("/api/chat/pause", {"client_msg_id": "pause_001"})[2])["duplicate"])
        self.assertEqual(len(self.spool_files()), 1)

    def test_unlock_spools_the_passphrase_and_never_logs_it(self):
        status, _, body = self.post("/api/chat/unlock", {"client_msg_id": "unlock_01", "passphrase": SECRET_PASSPHRASE})
        self.assertEqual(status, 200)
        self.assertNotIn(SECRET_PASSPHRASE.encode(), body)
        [spool_file] = self.spool_files()
        record = json.loads(spool_file.read_text())
        self.assertEqual((record["kind"], record["text"]), ("unlock", SECRET_PASSPHRASE))
        self.assertEqual(stat.S_IMODE(os.stat(spool_file).st_mode), 0o600)
        self.assertFalse((self.chat_dir / chat_event_log.LOG_FILENAME).exists())
        self.assertFalse(any(SECRET_PASSPHRASE in line for line in self.log_lines))

    def test_unlock_failure_paths_never_echo_or_log_the_passphrase(self):
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError(SECRET_PASSPHRASE)):
            status, _, body = self.post("/api/chat/unlock", {"client_msg_id": "unlock_02", "passphrase": SECRET_PASSPHRASE})
        self.assertEqual(status, 500)
        self.assertNotIn(SECRET_PASSPHRASE.encode(), body)
        self.assertFalse(any(SECRET_PASSPHRASE in line for line in self.log_lines))

    def test_unlock_caps_and_its_own_limit(self):
        self.assertEqual(self.post("/api/chat/unlock", {"client_msg_id": "unlock_03", "passphrase": ""})[0], 400)
        self.assertEqual(self.post("/api/chat/unlock", {"client_msg_id": "unlock_04", "passphrase": "x" * 513})[0], 400)
        self.assertEqual(self.post("/api/chat/unlock", raw_body=b'{"a":"' + b"x" * 2100 + b'"}')[0], 413)
        chat_endpoints.UNLOCK_LIMITER.reset()
        for index in range(5):
            self.assertEqual(self.post("/api/chat/unlock", {"client_msg_id": "unlock_1%d" % index,
                                                            "passphrase": "p"})[0], 200)
        status, headers, _ = self.post("/api/chat/unlock", {"client_msg_id": "unlock_20", "passphrase": "p"})
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)
        self.publish_lock_state("unlocked")
        self.assertEqual(self.send("msg_after_unlock")[0], 200)   # the send limit is separate


class EventsTest(ChatHttpTestBase):
    def setUp(self):
        super().setUp()
        for index in range(7):
            chat_event_log.append_event(self.chat_dir, "notice" if index % 2 else "status", "webchat", body=str(index))

    def test_after_and_limit_page_with_has_more(self):
        status, headers, body = self.get("/api/chat/events?after=2&limit=3")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        reply = json.loads(body)
        self.assertEqual([event["seq"] for event in reply["events"]], [3, 4, 5])
        self.assertEqual((reply["last_seq"], reply["has_more"], reply["lock"]), (5, True, None))
        reply = json.loads(self.get("/api/chat/events?after=5")[2])
        self.assertEqual(([event["seq"] for event in reply["events"]], reply["has_more"]), ([6, 7], False))

    def test_tail_returns_every_type_oldest_first(self):
        reply = json.loads(self.get("/api/chat/events?tail=3")[2])
        self.assertEqual([event["seq"] for event in reply["events"]], [5, 6, 7])
        self.assertEqual((reply["has_more"], reply["last_seq"]), (False, 7))

    def test_last_seq_never_runs_past_what_was_returned(self):
        reply = json.loads(self.get("/api/chat/events?after=7")[2])
        self.assertEqual((reply["events"], reply["last_seq"]), ([], 7))
        reply = json.loads(self.get("/api/chat/events?after=40")[2])
        self.assertEqual(reply["last_seq"], 40)

    def test_tail_of_an_empty_log_is_zero(self):
        empty_dir = Path(self.chat_tmp.name) / "empty"
        empty_dir.mkdir(mode=0o700)
        with mock.patch.object(chat_endpoints, "CHAT_DIR", empty_dir):
            reply = json.loads(self.get("/api/chat/events?tail=5")[2])
        self.assertEqual((reply["events"], reply["last_seq"], reply["has_more"]), ([], 0, False))

    def test_lock_field_follows_the_latest_lock_event(self):
        chat_event_log.append_event(self.chat_dir, "notice", "webchat", body="locked help", meta={"lock": "locked"})
        self.assertEqual(json.loads(self.get("/api/chat/events?tail=1")[2])["lock"], "locked")
        chat_event_log.append_event(self.chat_dir, "bubble_final", "webchat", body="ok", meta={"lock": "unlocked"})
        self.assertEqual(json.loads(self.get("/api/chat/events?after=0")[2])["lock"], "unlocked")

    def test_bad_params_are_400(self):
        for query in ("tail=0", "tail=501", "tail=x", "limit=0", "limit=501", "after=-1", "after=abc"):
            self.assertEqual(self.get("/api/chat/events?" + query)[0], 400, query)


class PresenceTest(ChatHttpTestBase):
    def test_presence_records_and_validates(self):
        self.assertEqual(self.post("/api/chat/presence", {"client_id": "device_01", "visible": True})[0], 200)
        self.assertTrue(chat_presence.PRESENCE.is_owner_present())
        self.assertEqual(self.post("/api/chat/presence", {"client_id": "device_01", "visible": False})[0], 200)
        self.assertFalse(chat_presence.PRESENCE.is_owner_present())
        self.assertEqual(self.post("/api/chat/presence", {"client_id": "x", "visible": True})[0], 400)
        self.assertEqual(self.post("/api/chat/presence", {"client_id": "device_01", "visible": "yes"})[0], 400)

    def test_presence_limit_is_120_per_minute(self):
        for _ in range(120):
            chat_endpoints.PRESENCE_LIMITER.try_acquire()
        status, headers, _ = self.post("/api/chat/presence", {"client_id": "device_01", "visible": True})
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)


if __name__ == "__main__":
    import unittest
    unittest.main()


class EventsIdentityTest(ChatHttpTestBase):
    """`gate` and `log_id` on events responses (contract #22: the client's on-device copy is keyed by them)."""

    def events(self):
        status, _, body = self.get("/api/chat/events?tail=5")
        self.assertEqual(status, 200)
        return json.loads(body)

    def test_gate_field_and_stable_log_id(self):
        self.publish_lock_state("unlocked")
        first = self.events()
        self.assertEqual(first["gate"], "on")
        self.assertRegex(first["log_id"], r"^[0-9a-f]{16}$")
        self.send("identity01")
        self.assertEqual(self.events()["log_id"], first["log_id"])   # appends keep the id

    def test_log_id_changes_when_the_log_is_replaced(self):
        self.publish_lock_state("unlocked")
        self.send("identity02")
        before = self.events()["log_id"]
        log_path = self.chat_dir / chat_event_log.LOG_FILENAME
        replacement = self.chat_dir / "replacement.jsonl"
        replacement.write_bytes(log_path.read_bytes().split(b"\n", 1)[1])   # drop line 1, new inode
        os.chmod(replacement, 0o600)
        os.replace(replacement, log_path)
        self.assertNotEqual(self.events()["log_id"], before)

    def test_head_seq_is_the_real_log_head_even_past_the_cursor(self):
        # `last_seq` echoes `after` when nothing is newer; `head_seq` lets a client see its cache is ahead.
        head = self.publish_lock_state("unlocked")
        status, _, body = self.get("/api/chat/events?after=%d" % (head + 50))
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["last_seq"], head + 50)
        self.assertEqual(data["head_seq"], head)
        self.assertEqual(self.events()["head_seq"], head)
