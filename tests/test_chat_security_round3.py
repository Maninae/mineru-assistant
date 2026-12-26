#!/usr/bin/env python3
"""Regression tests for the web app findings of security audit round 3 (test_r3_<id>_...).

- S9  no single request adds more than ~1 KB to the log; cookie-less lines are rate limited;
      past the soft size cap they stop.
- S10 a failed spool after the user_msg appends an `undelivered` marker; the retry that
      spools appends `delivered` (also after a restart, and on a duplicate when it failed).
- n14 cookie-less bodies that never send a byte do not hold the anonymous body slots.
- n15 a body cut at its deadline logs no traceback.
- n16 the log head starts over when the log is truncated in place.
- n17 pause and unlock never wait behind a send stuck on the log lock.
- n21 strict Content-Length (digits only, once), Transfer-Encoding refused.
- Unverified list: pause/unlock ledgers seeded at restart; spool names never collide.

New modules are reached through `sys.modules` (not imported by name), so this file also
runs against the pre-fix tree and fails there on behaviour, not on an ImportError.

Run: python3 -m pytest tests/test_chat_security_round3.py -q
"""

import fcntl
import io
import json
import logging
import os
import socket
import sys
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_endpoints import ChatHttpTestBase  # noqa: E402
from test_chat_security_round1 import raw_exchange, split_response  # noqa: E402

import bounded_http_server  # noqa: E402
import chat_endpoints  # noqa: E402
import chat_log_head  # noqa: E402
import chat_spool  # noqa: E402
import server as server_module  # noqa: E402,F401  (loads the dispatcher and its helper modules)
import unlock_gate  # noqa: E402
from lib import chat_event_log  # noqa: E402


def without_log_id(snapshot):
    """The head snapshot minus `log_id` (asserted in test_chat_endpoints.EventsIdentityTest)."""
    return {key: value for key, value in snapshot.items() if key != "log_id"}


LOG_BYTES_PER_REQUEST_LIMIT = 1024


def log_guard_module():
    """request_log_guard when present (None on the pre-fix tree)."""
    return sys.modules.get("request_log_guard")


class Round3Base(ChatHttpTestBase):
    def setUp(self):
        super().setUp()
        guard = log_guard_module()
        if guard is not None:
            guard.ANONYMOUS_LOG_BUDGET.reset()
        self.log_buffer = io.StringIO()
        self.records = []
        records = self.records
        buffer_handler = logging.StreamHandler(self.log_buffer)
        buffer_handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))

        class RecordCapture(logging.Handler):
            def emit(self, record):
                records.append(record)

        record_handler = RecordCapture()
        for handler in (buffer_handler, record_handler):
            logging.getLogger().addHandler(handler)
            self.addCleanup(logging.getLogger().removeHandler, handler)

    def log_bytes_during(self, action):
        """Formatted log bytes (as the launchd file would get them) written while `action` runs."""
        time.sleep(0.2)
        before = len(self.log_buffer.getvalue().encode("utf-8"))
        action()
        time.sleep(0.4)
        return len(self.log_buffer.getvalue().encode("utf-8")) - before

    def host(self):
        return "127.0.0.1:%d" % self.fx.port

    def owner_post_raw(self, path, framing_headers, body):
        head = ("POST %s HTTP/1.1\r\nHost: %s\r\nCookie: %s\r\nOrigin: %s\r\nContent-Type: application/json\r\n"
                % (path, self.host(), self.cookie, self.origin())).encode()
        return split_response(raw_exchange(self.fx.port, head + framing_headers + b"\r\n" + body))

    def unlock_head(self, content_length):
        return ("POST /api/unlock HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nContent-Type: application/json\r\n"
                "Content-Length: %d\r\n\r\n" % (self.host(), self.origin(), content_length)).encode()


class R3S9LogBoundTest(Round3Base):
    def test_r3_s9_one_64kb_request_line_adds_under_1kb_of_log(self):
        request = ("GET /lock?" + "q" * 64000 + " HTTP/1.1\r\nHost: %s\r\n\r\n" % self.host()).encode()
        grown = self.log_bytes_during(lambda: raw_exchange(self.fx.port, request))
        self.assertGreater(grown, 0)   # the request is still logged, just bounded
        self.assertLess(grown, LOG_BYTES_PER_REQUEST_LIMIT)

    def test_r3_s9_long_host_content_type_and_origin_are_cut(self):
        cases = [
            ("GET /lock HTTP/1.1\r\nHost: %s\r\n\r\n" % ("a" * 4000)).encode(),
            ("POST /api/unlock?%s HTTP/1.1\r\nHost: %s\r\nContent-Type: %s\r\nContent-Length: 2\r\n\r\n{}"
             % ("q" * 60000, self.host(), "t" * 3000)).encode(),
            ("POST /api/unlock HTTP/1.1\r\nHost: %s\r\nContent-Type: application/json\r\nOrigin: https://%s\r\n"
             "Content-Length: 2\r\n\r\n{}" % (self.host(), "e" * 6000)).encode(),
            ("GET /x/%s HTTP/1.1\r\nHost: %s\r\nCookie: %s\r\n\r\n" % ("\x1b" * 20000, self.host(), self.cookie)).encode(),
        ]
        for request in cases:
            grown = self.log_bytes_during(lambda: raw_exchange(self.fx.port, request))
            self.assertLess(grown, LOG_BYTES_PER_REQUEST_LIMIT, request[:40])
        self.assertNotIn("\x1b", self.log_buffer.getvalue())

    def test_r3_s9_cookieless_lines_are_rate_limited_and_the_owner_is_not(self):
        guard = log_guard_module()
        self.assertIsNotNone(guard, "request_log_guard is missing")
        with mock.patch.object(guard, "ANONYMOUS_LOG_BUDGET", guard.AnonymousLogBudget(burst=5, per_second=0.0)):
            for _ in range(30):
                raw_exchange(self.fx.port, ("GET /lock HTTP/1.1\r\nHost: %s\r\n\r\n" % self.host()).encode())
            for _ in range(10):
                raw_exchange(self.fx.port, b"GET /lock HTTP/1.1\r\nHost: evil.example\r\n\r\n")
            self.assertEqual(self.get("/api/chat/events?tail=1")[0], 200)
            time.sleep(0.3)
        lock_lines = [line for line in self.log_lines if '"GET /lock HTTP/1.1"' in line]
        host_lines = [line for line in self.log_lines if line.startswith("host rejected")]
        self.assertLessEqual(len(lock_lines) + len(host_lines), 5)
        self.assertTrue(any("/api/chat/events" in line for line in self.log_lines))   # owner line always logged

    def test_r3_s9_suppressed_lines_are_summarized_and_the_size_cap_stops_them(self):
        guard = log_guard_module()
        self.assertIsNotNone(guard, "request_log_guard is missing")
        now = [100.0]
        budget = guard.AnonymousLogBudget(burst=1, per_second=1.0, clock=lambda: now[0], log_size=lambda: 0)
        self.assertEqual(budget.take(), 0)
        self.assertIsNone(budget.take())
        self.assertIsNone(budget.take())
        now[0] += 1.5
        self.assertEqual(budget.take(), 2)   # the caller logs "2 ... suppressed" before its line
        capped = guard.AnonymousLogBudget(burst=50, log_size=lambda: guard.LOG_FILE_SOFT_CAP_BYTES + 1)
        self.assertEqual([capped.take() for _ in range(5)], [None] * 5)
        self.assertEqual(sum("log file over" in record.getMessage() for record in self.records), 1)


class R3S10DeliveryMarkerTest(Round3Base):
    def markers(self):
        return [(event.get("body"), event["meta"]) for event in self.log_events()
                if event["type"] == "notice" and set(event.get("meta", {})) & {"undelivered", "delivered"}]

    def test_r3_s10_failed_spool_appends_an_undelivered_marker(self):
        self.publish_lock_state("unlocked")
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError("disk full")):
            self.assertEqual(self.send("r3_s10_msg01")[0], 500)
            self.assertEqual(self.send("r3_s10_msg01")[0], 500)   # a second failure adds no second marker
        self.assertEqual(self.markers(), [(None, {"undelivered": "r3_s10_msg01"})])
        self.assertEqual(len(self.user_msg_events()), 1)
        self.assertEqual(self.spool_files(), [])

    def test_r3_s10_retry_that_spools_appends_delivered(self):
        self.publish_lock_state("unlocked")
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError("disk full")):
            self.send("r3_s10_msg02")
        status, _, body = self.send("r3_s10_msg02")
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, False))
        self.assertEqual(self.markers(), [(None, {"undelivered": "r3_s10_msg02"}), (None, {"delivered": "r3_s10_msg02"})])
        self.assertEqual(self.send("r3_s10_msg02")[0], 200)   # later duplicates add nothing
        self.assertEqual(len(self.markers()), 2)
        self.assertEqual(len(self.spool_files()), 1)

    def test_r3_s10_retry_after_a_restart_re_spools_and_marks_delivered(self):
        self.publish_lock_state("unlocked")
        chat_event_log.append_event(self.chat_dir, "turn_end", "daemon")   # makes the compaction inference reachable
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError("disk full")):
            self.send("r3_s10_msg03")
        chat_event_log.append_event(self.chat_dir, "turn_end", "daemon")
        chat_endpoints.LEDGER.clear()   # restart
        status, _, body = self.send("r3_s10_msg03")
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, False))
        self.assertEqual(len(self.spool_files()), 1)
        self.assertEqual(self.markers()[-1], (None, {"delivered": "r3_s10_msg03"}))

    def test_r3_s10_a_failed_delivered_marker_is_retried_on_the_next_duplicate(self):
        self.publish_lock_state("unlocked")
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError("disk full")):
            self.send("r3_s10_msg04")
        real_append = chat_event_log.append_event

        def refuse_delivered(chat_dir, event_type, origin, **kwargs):
            if (kwargs.get("meta") or {}).get("delivered"):
                raise chat_event_log.ChatEventLogLockTimeout("held")
            return real_append(chat_dir, event_type, origin, **kwargs)

        with mock.patch.object(chat_event_log, "append_event", side_effect=refuse_delivered):
            self.assertEqual(self.send("r3_s10_msg04")[0], 200)   # spooled: the message itself is delivered
        self.assertEqual(self.markers(), [(None, {"undelivered": "r3_s10_msg04"})])
        status, _, body = self.send("r3_s10_msg04")   # the client's resend from "Not sent / Retry"
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, True))
        self.assertEqual(self.markers()[-1], (None, {"delivered": "r3_s10_msg04"}))
        self.assertEqual(len(self.spool_files()), 1)


class R3N14BodySlotTest(Round3Base):
    def test_r3_n14_silent_bodies_hold_no_anonymous_body_slot(self):
        held = []
        self.addCleanup(lambda: [sock.close() for sock in held])
        for _ in range(bounded_http_server.MAX_ANONYMOUS_BODY_READS + 2):
            sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
            sock.sendall(self.unlock_head(64))   # declares a body, never sends a byte of it
            held.append(sock)
        time.sleep(0.3)
        status, _, body = split_response(raw_exchange(self.fx.port, self.unlock_head(2) + b"{}"))
        self.assertNotEqual(status, 503, body)
        self.assertEqual(status, 401)   # it reached the handler (the fixture has no passphrase)
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 1.0)   # the silent ones count nothing

    def test_r3_n14_silent_bodies_are_dropped_at_the_first_byte_deadline(self):
        with mock.patch.object(bounded_http_server, "BODY_FIRST_BYTE_SECONDS", 0.5, create=True):
            sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
            self.addCleanup(sock.close)
            sock.sendall(self.unlock_head(64))
            sock.settimeout(3.0)
            started = time.monotonic()
            try:
                reply = sock.recv(4096)
            except OSError:
                reply = b""
            elapsed = time.monotonic() - started
        self.assertEqual(reply, b"")   # dropped, no response, no handler
        self.assertLess(elapsed, 1.5)
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 0.0)


class R3N15TracebackTest(Round3Base):
    def test_r3_n15_a_body_cut_at_its_deadline_logs_no_traceback(self):
        self.publish_lock_state("unlocked")
        with mock.patch.object(bounded_http_server, "BODY_DEADLINE_SECONDS", 0.6):
            for cookie in (None, self.cookie):
                head = ("POST /api/chat/presence HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nContent-Type: application/json\r\n"
                        "%sContent-Length: 100\r\n\r\n{" % (self.host(), self.origin(),
                                                            "Cookie: %s\r\n" % cookie if cookie else "")).encode()
                sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
                sock.sendall(head)
                time.sleep(1.5)
                sock.close()
        time.sleep(0.3)
        self.assertEqual([record.getMessage() for record in self.records if record.exc_info], [])
        self.assertFalse(any("handler crashed" in record.getMessage() for record in self.records))
        self.assertNotIn("Traceback", self.log_buffer.getvalue())


class R3N16TruncationTest(Round3Base):
    def test_r3_n16_head_starts_over_after_in_place_truncation(self):
        for _ in range(5):
            self.publish_lock_state("unlocked")
        head = chat_log_head.head_for(self.chat_dir)
        self.assertEqual(head.snapshot()["lock"], "unlocked")
        log_path = self.chat_dir / chat_event_log.LOG_FILENAME
        inode = os.stat(log_path).st_ino
        with open(log_path, "r+b") as handle:   # same inode, shorter file
            handle.truncate(0)
            handle.write((json.dumps({"v": 1, "seq": 1, "ts": 1.0, "type": "notice", "origin": "webchat",
                                      "meta": {"lock": "locked"}}) + "\n").encode())
        self.assertEqual(os.stat(log_path).st_ino, inode)
        self.assertEqual(without_log_id(head.snapshot()), {"last_seq": 1, "lock": "locked"})
        with open(log_path, "r+b") as handle:
            handle.truncate(0)
        self.assertEqual(without_log_id(head.snapshot()), {"last_seq": 0, "lock": None})
        self.assertEqual(self.send("r3_n16_msg01")[0], 423)   # unknown fails closed


class R3N17LockSeparationTest(Round3Base):
    def test_r3_n17_pause_and_unlock_do_not_wait_behind_a_stuck_send(self):
        self.publish_lock_state("unlocked")
        lock_fd = os.open(str(self.chat_dir / chat_event_log.LOCK_FILENAME), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)   # another writer holds the log lock: send waits its full 2 s
        send_result = []
        sender = threading.Thread(target=lambda: send_result.append(self.send("r3_n17_send1")[0]))
        try:
            sender.start()
            time.sleep(0.3)
            started = time.monotonic()
            pause_status = self.post("/api/chat/pause", {"client_msg_id": "r3_n17_pause1"})[0]
            unlock_status = self.post("/api/chat/unlock", {"client_msg_id": "r3_n17_unlk1", "passphrase": "pp"})[0]
            elapsed = time.monotonic() - started
        finally:
            sender.join(5)
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        self.assertEqual((pause_status, unlock_status), (200, 200))
        self.assertLess(elapsed, 0.8)
        self.assertEqual(send_result, [503])


class R3N21FramingTest(Round3Base):
    def test_r3_n21_content_length_must_be_one_digits_only_value(self):
        good = json.dumps({"client_id": "r3_n21_dev01", "visible": True}).encode()
        status, _, _ = self.owner_post_raw("/api/chat/presence", b"Content-Length: %d\r\n" % len(good), good)
        self.assertEqual(status, 200)
        status, _, _ = self.owner_post_raw("/api/chat/presence", b"Content-Length:  %d \r\n" % len(good), good)
        self.assertEqual(status, 200)   # optional whitespace is legal
        bad_framings = [
            b"Content-Length: %s\r\n" % "_".join(str(len(good))).encode(),   # "4_2": int() accepts it
            b"Content-Length: +%d\r\n" % len(good),
            b"Content-Length: %d\r\nContent-Length: %d\r\n" % (len(good), len(good)),
            b"Content-Length: 5\r\nContent-Length: %d\r\n" % len(good),
            b"Content-Length: \xd9\xa1%d\r\n" % len(good),   # a non-ASCII digit int() would accept
            b"Transfer-Encoding: chunked\r\n",
            b"Transfer-Encoding: chunked\r\nContent-Length: %d\r\n" % len(good),
        ]
        for framing in bad_framings:
            status, headers, body = self.owner_post_raw("/api/chat/presence", framing, good)
            self.assertEqual(status, 400, framing)
            self.assertIn("content-security-policy", headers)
        self.assertEqual(json.loads(self.owner_post_raw("/api/chat/presence", bad_framings[-2], good)[2]),
                         {"error": "transfer-encoding not supported"})


class R3SpoolLedgerTest(Round3Base):
    def test_r3_unlock_retried_after_a_restart_is_a_duplicate(self):
        self.assertEqual(json.loads(self.post("/api/chat/unlock", {"client_msg_id": "r3_unlock_01",
                                                                    "passphrase": "pp"})[2])["duplicate"], False)
        for spool_file in self.spool_files():   # the daemon drains and acks it
            spool_file.unlink()
        chat_event_log.append_event(self.chat_dir, "ack", "daemon", meta={"client_msg_ids": ["r3_unlock_01"],
                                                                         "state": "received"})
        for ledger in chat_endpoints.SPOOL_ONLY_LEDGERS.values():   # restart
            ledger.clear()
        status, _, body = self.post("/api/chat/unlock", {"client_msg_id": "r3_unlock_01", "passphrase": "pp"})
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, True))
        self.assertEqual(self.spool_files(), [])
        # A send id the daemon acked is not seeded into pause/unlock (no cross-route swallowing).
        self.publish_lock_state("unlocked")
        self.assertEqual(self.send("r3_shared_01")[0], 200)
        chat_event_log.append_event(self.chat_dir, "ack", "daemon", meta={"client_msg_ids": ["r3_shared_01"]})
        for ledger in chat_endpoints.SPOOL_ONLY_LEDGERS.values():
            ledger.clear()
        self.assertEqual(json.loads(self.post("/api/chat/pause", {"client_msg_id": "r3_shared_01"})[2])["duplicate"], False)

    def test_r3_spool_names_never_collide(self):
        names = {chat_spool.write_spool_item(self.chat_dir, "text", "r3_same_ms01", text="a", now_epoch=1700000000.0),
                 chat_spool.write_spool_item(self.chat_dir, "pause", "r3_same_ms01", now_epoch=1700000000.0)}
        self.assertEqual(len(names), 2)
        self.assertEqual(len(self.spool_files()), 2)
