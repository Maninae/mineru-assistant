#!/usr/bin/env python3
"""Regression tests for the web app nits of security audit round 6 (test_r6_<id>_...).

- n28 the lockout fails closed: an unreadable (not missing) state file answers 429; a failure
      whose write fails is still counted (in memory).
- n29 the unlock-outcome log never blocks on a planted FIFO, refuses non-regular files, and
      still appends when its rotation fails.
- n30 log rotation never walks from an already-rotated name to `.1.1`.
- n31 an in-flight request (handler phase) is evicted only when nothing still reading
      headers or a body can be.
- n32 any presented valid `mineru_unlock` value is accepted, not only the first.
- n33 the stderr log file is made 0600 at startup.
S14 (lock-mode switch) is browser behaviour: frontend/drive_r6_modeswitch.py (test_r6_s14_*).

Run: python3 -m pytest tests/test_chat_security_round6.py -q
"""

import builtins
import errno
import json
import os
import socket
import stat
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_security_round1 import split_response  # noqa: E402
from test_chat_security_round3 import Round3Base, log_guard_module  # noqa: E402

import bounded_http_server  # noqa: E402
import config  # noqa: E402
import unlock_gate  # noqa: E402


class ShutdownOnlySocket:
    def shutdown(self, _how):
        return None


class R6Base(Round3Base):
    def unlock_status(self, passphrase="wrong-r6", timeout=5.0):
        body = json.dumps({"passphrase": passphrase}).encode()
        sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=timeout)
        try:
            sock.sendall(("POST /api/unlock HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nContent-Type: application/json\r\n"
                          "Content-Length: %d\r\n\r\n" % (self.host(), self.origin(), len(body))).encode() + body)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            sock.close()
        status, headers, _ = split_response(b"".join(chunks))
        return status, headers


class R6N28LockoutFailClosedTest(R6Base):
    def test_r6_n28_an_unreadable_lockout_file_answers_429(self):
        unlock_gate.reset_lockout()
        lockout_path = str(unlock_gate.UNLOCK_LOCKOUT_PATH)
        real_open = builtins.open

        def emfile_for_the_lockout_file(path, *args, **kwargs):
            if str(path) == lockout_path:
                raise OSError(errno.EMFILE, "Too many open files")
            return real_open(path, *args, **kwargs)

        reads = []
        with mock.patch.object(builtins, "open", side_effect=emfile_for_the_lockout_file), \
                mock.patch.object(unlock_gate, "read_passphrase_hash_from_keychain", side_effect=lambda: reads.append(1)):
            status, headers = self.unlock_status()
        self.assertEqual(status, 429)
        self.assertTrue(headers.get("retry-after"))
        self.assertEqual(reads, [])   # no compute while the lockout state is unknown

    def test_r6_n28_a_failed_lockout_write_still_counts_the_failure(self):
        unlock_gate.reset_lockout()
        with mock.patch.object(unlock_gate, "save_lockout_state", side_effect=OSError(errno.ENOSPC, "full")):
            statuses = [self.unlock_status()[0] for _ in range(5)]
            self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 4.0)
        self.assertEqual(statuses, [401, 401, 401, 401, 429])   # the 4th started a window held in memory
        unlock_gate.reset_lockout()


class R6N28RecordWhileUnreadableTest(R6Base):
    def test_r6_n28_a_failure_recorded_while_the_file_is_unreadable_never_lowers_its_count(self):
        unlock_gate.save_lockout_state({"fail_count": 14.0, "locked_until": time.time() + 3600})
        lockout_path = str(unlock_gate.UNLOCK_LOCKOUT_PATH)
        real_open = builtins.open

        def emfile_for_the_lockout_file(path, *args, **kwargs):
            if str(path) == lockout_path:
                raise OSError(errno.EMFILE, "Too many open files")
            return real_open(path, *args, **kwargs)

        with mock.patch.object(builtins, "open", side_effect=emfile_for_the_lockout_file):
            unlock_gate.record_failed_unlock()
        self.assertGreaterEqual(unlock_gate.load_lockout_state()["fail_count"], 14.0)
        self.assertIsNotNone(unlock_gate.current_lockout_retry_after())
        unlock_gate.reset_lockout()


class R6N29OutcomeLogTest(R6Base):
    def outcome_log(self):
        return Path(config.STATE_DIR) / "unlock-outcomes.log"

    def test_r6_n29_a_planted_fifo_never_blocks_an_unlock(self):
        unlock_gate.reset_lockout()
        log_path = self.outcome_log()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(str(log_path), 0o600)

        def release_a_blocked_writer():
            try:   # a pre-fix server blocks in open() until a reader appears
                reader = os.open(str(log_path), os.O_RDONLY | os.O_NONBLOCK)
            except FileNotFoundError:
                return   # the fixture already removed the state dir
            time.sleep(0.2)
            os.close(reader)

        self.addCleanup(release_a_blocked_writer)
        started = time.monotonic()
        try:
            status = self.unlock_status(timeout=3.0)[0]
        except socket.timeout:
            status = "timeout"
        self.assertEqual(status, 401)
        self.assertLess(time.monotonic() - started, 2.0)

    def test_r6_n29_a_failed_rotation_still_appends(self):
        outcome_log = sys.modules["unlock_outcome_log"]
        log_path = self.outcome_log()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_bytes(b"x" * (outcome_log.MAX_OUTCOME_LOG_BYTES + 10))
        os.chmod(str(log_path), 0o600)
        with mock.patch.object(outcome_log.os, "replace", side_effect=OSError(errno.EACCES, "denied")):
            outcome_log.record_unlock_outcome("failed unlock attempt (1 in a row)")
        self.assertTrue(log_path.read_bytes().endswith(b"failed unlock attempt (1 in a row)\n"))


class R6N30RotationTest(R6Base):
    def test_r6_n30_rotation_never_walks_from_a_rotated_name(self):
        guard = log_guard_module()
        with tempfile.TemporaryDirectory(prefix="r6-rotate-") as scratch:
            stuck_path = os.path.join(os.path.realpath(scratch), "webapp.err.1")   # where a double fault leaves fd 2
            log_fd = os.open(stuck_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(log_fd, b"x" * 2000)
                self.assertFalse(guard.rotate_log_fd_if_over_cap(log_fd, 1000, sibling_fds=()))
                self.assertEqual(sorted(os.listdir(scratch)), ["webapp.err.1"])
            finally:
                os.close(log_fd)


class R6N31EvictionTest(R6Base):
    def test_r6_n31_an_in_flight_request_is_evicted_last(self):
        tracker = bounded_http_server.ConnectionTracker(2)
        in_flight = tracker.admit(ShutdownOnlySocket())
        tracker.set_deadline(in_flight, None)   # headers in: its handler (an unlock) is running
        reading = tracker.admit(ShutdownOnlySocket())   # newer, still reading its headers
        tracker.admit(ShutdownOnlySocket())
        self.assertFalse(in_flight.evicted)
        self.assertTrue(reading.evicted)


class R6N32CookieTest(R6Base):
    def test_r6_n32_any_valid_presented_cookie_is_accepted(self):
        valid = self.cookie
        planted = "%s=%s" % (unlock_gate.UNLOCK_COOKIE_NAME, "A" * 43)
        for cookie_header in (planted + "; " + valid, valid + "; " + planted):
            self.assertEqual(self.get("/api/chat/events?tail=1", headers={"Cookie": cookie_header}, cookie=False)[0],
                             200, cookie_header[:30])
        self.assertEqual(self.get("/api/chat/events?tail=1", headers={"Cookie": planted}, cookie=False)[0], 401)


class R6N33LogModeTest(R6Base):
    def test_r6_n33_the_stderr_log_file_is_made_0600_at_startup(self):
        guard = log_guard_module()
        self.assertTrue(hasattr(guard, "tighten_stderr_log_mode"), "no startup chmod of the log")
        with tempfile.TemporaryDirectory(prefix="r6-mode-") as scratch:
            log_path = os.path.join(scratch, "webapp.err")
            previous_umask = os.umask(0o022)
            try:
                handle = open(log_path, "a")
            finally:
                os.umask(previous_umask)
            try:
                self.assertEqual(stat.S_IMODE(os.stat(log_path).st_mode), 0o644)
                with mock.patch.object(guard.sys, "stderr", handle):
                    guard.tighten_stderr_log_mode()
                self.assertEqual(stat.S_IMODE(os.stat(log_path).st_mode), 0o600)
            finally:
                handle.close()
