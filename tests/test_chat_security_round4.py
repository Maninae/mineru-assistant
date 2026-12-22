#!/usr/bin/env python3
"""Regression tests for the web app findings of security audit round 4 (test_r4_<id>_...).

- S11 unlock success, each counted failure and lockout start are logged outside the
      cookie-less budget (also past the log size cap); the app rotates its own stderr log.
- n22 a request target urlsplit refuses is a 400; handle_error writes one budgeted line, never
      a traceback.
- n23 eviction warnings are rate limited in time.
- stall: cookie-less bodies stalled one byte in cannot starve a complete unlock body.
- Unverified list: a retry spools the LOGGED text; same-millisecond spool names keep arrival
  order; pause/unlock seeding keeps the newest ids; the log head notices truncate-and-regrow.

Modules added in round 4 are reached through `sys.modules` / attributes so this file also
runs against the round-3 tree and fails there on behaviour.

Run: python3 -m pytest tests/test_chat_security_round4.py -q
"""

import hashlib
import json
import logging
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_security_round1 import raw_exchange, split_response  # noqa: E402
from test_chat_security_round3 import Round3Base, log_guard_module  # noqa: E402

import bounded_http_server  # noqa: E402
import chat_endpoints  # noqa: E402
import chat_log_head  # noqa: E402
import chat_spool  # noqa: E402
import unlock_gate  # noqa: E402
from lib import chat_event_log  # noqa: E402

TEST_GATE_PASSPHRASE = "r4-test-gate-words-3381"


class R4S11UnlockLoggingTest(Round3Base):
    def unlock(self, passphrase):
        body = json.dumps({"passphrase": passphrase}).encode()
        return split_response(raw_exchange(self.fx.port, (
            "POST /api/unlock HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nContent-Type: application/json\r\n"
            "Content-Length: %d\r\n\r\n" % (self.host(), self.origin(), len(body))).encode() + body))[0]

    def gate_lines(self):
        return [record.getMessage() for record in self.records if record.getMessage().startswith("passphrase-gate:")]

    def run_outcomes(self):
        unlock_gate.reset_lockout()
        statuses = [self.unlock("wrong-guess-%d" % index) for index in range(4)]
        unlock_gate.reset_lockout()
        expected_hash = hashlib.sha256(TEST_GATE_PASSPHRASE.encode()).hexdigest()
        with mock.patch.object(unlock_gate, "read_passphrase_hash_from_keychain", return_value=expected_hash):
            statuses.append(self.unlock(TEST_GATE_PASSPHRASE))
        time.sleep(0.3)
        return statuses

    def assert_outcomes_logged(self, statuses):
        self.assertEqual(statuses, [401, 401, 401, 401, 200])
        lines = self.gate_lines()
        self.assertEqual([line for line in lines if "failed unlock attempt" in line],
                         ["passphrase-gate: failed unlock attempt (%d in a row)" % count for count in (1, 2, 3, 4)])
        self.assertTrue(any("lockout started" in line for line in lines))
        self.assertTrue(any("unlock succeeded" in line for line in lines))
        everything = self.log_buffer.getvalue()
        self.assertNotIn(TEST_GATE_PASSPHRASE, everything)
        self.assertNotIn("wrong-guess", everything)

    def test_r4_s11_unlock_outcomes_survive_a_spent_budget(self):
        guard = log_guard_module()
        spent = guard.AnonymousLogBudget(burst=1, per_second=0.0)
        spent.take()
        with mock.patch.object(guard, "ANONYMOUS_LOG_BUDGET", spent):
            for _ in range(20):
                raw_exchange(self.fx.port, ("GET /x HTTP/1.1\r\nHost: %s\r\n\r\n" % self.host()).encode())
            self.assert_outcomes_logged(self.run_outcomes())

    def test_r4_s11_unlock_outcomes_survive_the_over_cap_state(self):
        guard = log_guard_module()
        over_cap = guard.AnonymousLogBudget(log_size=lambda: guard.LOG_FILE_SOFT_CAP_BYTES + 1)
        with mock.patch.object(guard, "ANONYMOUS_LOG_BUDGET", over_cap):
            self.assert_outcomes_logged(self.run_outcomes())

    def test_r4_s11_the_app_rotates_its_own_log_file(self):
        guard = log_guard_module()
        self.assertTrue(hasattr(guard, "rotate_log_fd_if_over_cap"), "no in-app log rotation")
        with tempfile.TemporaryDirectory(prefix="r4-rotate-") as scratch:
            log_path = Path(scratch) / "webapp.err"
            log_fd = os.open(str(log_path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            sibling_fd = os.dup(log_fd)   # like launchd's stdout when both point at one file
            try:
                os.write(log_fd, b"x" * 300)
                self.assertFalse(guard.rotate_log_fd_if_over_cap(log_fd, 1000, sibling_fds=(sibling_fd,)))
                os.write(log_fd, b"y" * 800)
                self.assertTrue(guard.rotate_log_fd_if_over_cap(log_fd, 1000, sibling_fds=(sibling_fd,)))
                os.write(log_fd, b"after\n")
                os.write(sibling_fd, b"sibling\n")
                self.assertEqual(log_path.read_bytes(), b"after\nsibling\n")
                self.assertEqual(len((Path(scratch) / "webapp.err.1").read_bytes()), 1100)
                self.assertEqual(os.stat(log_path).st_mode & 0o077, 0)
            finally:
                os.close(log_fd)
                os.close(sibling_fd)
        read_end, write_end = os.pipe()
        try:
            self.assertFalse(guard.rotate_log_fd_if_over_cap(write_end, 0))   # not a regular file: untouched
        finally:
            os.close(read_end)
            os.close(write_end)


class R4N22RequestTargetTest(Round3Base):
    def test_r4_n22_a_target_urlsplit_refuses_is_a_400_without_a_traceback(self):
        request = ("GET http://[x/ HTTP/1.1\r\nHost: %s\r\n\r\n" % self.host()).encode()
        before = len(self.log_buffer.getvalue())
        status, headers, body = split_response(raw_exchange(self.fx.port, request))
        time.sleep(0.3)
        self.assertEqual((status, json.loads(body)), (400, {"error": "bad request target"}))
        self.assertIn("content-security-policy", headers)
        self.assertEqual([record.getMessage() for record in self.records if record.exc_info], [])
        self.assertNotIn("Traceback", self.log_buffer.getvalue())
        self.assertLess(len(self.log_buffer.getvalue()) - before, 1024)

    def test_r4_n22_handle_error_writes_one_budgeted_line_and_never_a_traceback(self):
        guard = log_guard_module()
        for spent in (False, True):
            budget = guard.AnonymousLogBudget(burst=0 if spent else 5, per_second=0.0)
            with mock.patch.object(guard, "ANONYMOUS_LOG_BUDGET", budget):
                before = len(self.records)
                try:
                    raise ValueError("Invalid IPv6 URL " + "z" * 5000)
                except ValueError:
                    self.fx.httpd.handle_error(None, ("127.0.0.1", 1))
                new_records = self.records[before:]
            self.assertTrue(all(record.exc_info is None for record in new_records))
            self.assertTrue(all("zzzz" not in record.getMessage() for record in new_records))
            self.assertEqual(len(new_records), 0 if spent else 1)


class FakeSocket:
    def shutdown(self, _how):
        return None


class R4N23EvictionWarningTest(Round3Base):
    def test_r4_n23_eviction_warnings_are_time_limited(self):
        now = [1000.0]
        tracker = bounded_http_server.ConnectionTracker(1, clock=lambda: now[0])
        records = [record for record in self.records]
        for _ in range(251):
            tracker.admit(FakeSocket())
        warnings = [record for record in self.records[len(records):] if "connection table" in record.getMessage()]
        self.assertEqual(len(warnings), 1)
        now[0] += 61.0
        tracker.admit(FakeSocket())
        warnings = [record for record in self.records[len(records):] if "connection table" in record.getMessage()]
        self.assertEqual(len(warnings), 2)
        self.assertIn("251 unauthenticated or expired connections dropped so far", warnings[1].getMessage())


class R4SendRetryTextTest(Round3Base):
    def spooled_texts(self):
        return [json.loads(path.read_text())["text"] for path in self.spool_files()]

    def test_r4_a_retry_spools_the_logged_text_not_the_retry_text(self):
        self.publish_lock_state("unlocked")
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError("disk full")):
            self.send("r4_text_0001", "the words in the transcript")
        self.assertEqual(self.send("r4_text_0001", "different words")[0], 200)
        self.assertEqual(self.spooled_texts(), ["the words in the transcript"])

    def test_r4_after_a_restart_the_retry_spools_the_logged_text(self):
        self.publish_lock_state("unlocked")
        with mock.patch.object(chat_spool, "write_spool_item", side_effect=OSError("disk full")):
            self.send("r4_text_0002", "logged before the restart")
        chat_endpoints.LEDGER.clear()
        self.assertEqual(self.send("r4_text_0002", "a different retry body")[0], 200)
        self.assertEqual(self.spooled_texts(), ["logged before the restart"])


class R4SpoolOrderTest(Round3Base):
    def test_r4_same_millisecond_spool_names_keep_arrival_order(self):
        arrival = ["zz_r4_first1", "mm_r4_second", "aa_r4_third1"]
        with mock.patch.object(chat_spool.time, "time", return_value=1900000000.123):
            for client_msg_id in arrival:
                chat_spool.write_spool_item(self.chat_dir, "pause", client_msg_id)
        names = sorted(path.name for path in self.spool_files())
        self.assertEqual([name.split("-", 1)[1][:-5] for name in names], arrival)


class R4SpoolOnlySeedTest(Round3Base):
    def test_r4_pause_unlock_seed_keeps_the_newest_ids(self):
        # 2100 acked unlock ids; each newer one sorts EARLIER as a string.
        acked = ["u%07d_r4" % (5000 - index) for index in range(2100)]
        chat_event_log.append_event(self.chat_dir, "ack", "daemon", meta={"client_msg_ids": acked, "state": "received"})
        for ledger in chat_endpoints.SPOOL_ONLY_LEDGERS.values():
            ledger.clear()
        status, _, body = self.post("/api/chat/unlock", {"client_msg_id": acked[-1], "passphrase": "pp"})
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, True))
        self.assertEqual(self.spool_files(), [])


class R4LogHeadRegrowTest(Round3Base):
    def test_r4_head_notices_truncate_and_regrow_in_place(self):
        for _ in range(3):
            self.publish_lock_state("unlocked")
        head = chat_log_head.head_for(self.chat_dir)
        self.assertEqual(head.snapshot()["lock"], "unlocked")
        log_path = self.chat_dir / chat_event_log.LOG_FILENAME
        old_size = os.stat(log_path).st_size
        line = json.dumps({"v": 1, "seq": 1, "ts": 2.0, "type": "notice", "origin": "webchat",
                           "body": "p" * (old_size * 2), "meta": {"lock": "locked"}}) + "\n"
        with open(log_path, "r+b") as handle:   # same inode, rewritten and now LONGER than before
            handle.truncate(0)
            handle.write(line.encode())
        self.assertGreater(os.stat(log_path).st_size, old_size)
        self.assertEqual(head.snapshot()["lock"], "locked")
        self.assertEqual(self.send("r4_regrow_01")[0], 423)


class R4OneByteStallTest(Round3Base):
    def test_r4_stall_one_byte_stalls_cannot_starve_a_complete_unlock(self):
        held = []
        self.addCleanup(lambda: [sock.close() for sock in held])
        for _ in range(bounded_http_server.MAX_ANONYMOUS_BODY_READS + 4):
            sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
            sock.sendall(self.unlock_head(64) + b"{")   # one byte of a 64-byte body, then nothing
            held.append(sock)
        time.sleep(0.4)
        statuses = [split_response(raw_exchange(self.fx.port, self.unlock_head(2) + b"{}"))[0] for _ in range(3)]
        self.assertEqual(statuses, [401, 401, 401])   # reached the handler every time
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 3.0)
