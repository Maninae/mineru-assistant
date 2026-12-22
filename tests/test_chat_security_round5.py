#!/usr/bin/env python3
"""Regression tests for the web app findings of security audit round 5 (test_r5_<id>_...).

- S13 unlock attempts are evaluated one at a time: concurrent wrong guesses meet the lockout
      the previous one opened (40 at once -> 4 evaluated, 36 answered 429).
- n25 the log head notices an in-place rewrite that keeps line 1 (tail fingerprint).
- n24 a failed open of the fresh log file moves nothing (no walk to `.1.1`).
- n26 unlock outcomes also go to a private, small `<state>/unlock-outcomes.log` (0600).
- n27 the rotated generation is 0600 even when launchd created the file 0644.
S12 (the outbox timer re-checks the 2-minute rule) is JavaScript: checked by
frontend/drive_r4_undelivered.py s16-old (spool healed before the clock jump, 0 spool files).

Run: python3 -m pytest tests/test_chat_security_round5.py -q
"""

import collections
import errno
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_security_round1 import split_response  # noqa: E402
from test_chat_security_round3 import Round3Base, log_guard_module  # noqa: E402

import chat_log_head  # noqa: E402
import config  # noqa: E402
from lib import chat_event_log  # noqa: E402
import socket  # noqa: E402
import unlock_gate  # noqa: E402

KEYCHAIN_READ_SECONDS = 0.03
CONCURRENT_GUESSES = 40


class R5S13UnlockRaceTest(Round3Base):
    def test_r5_s13_concurrent_wrong_guesses_are_evaluated_in_turn(self):
        unlock_gate.reset_lockout()
        reads = []

        def slow_keychain_read():
            reads.append(1)
            time.sleep(KEYCHAIN_READ_SECONDS)
            return hashlib.sha256(b"the-real-passphrase-r5").hexdigest()

        barrier = threading.Barrier(CONCURRENT_GUESSES)
        results = []
        results_lock = threading.Lock()

        def guess(index):
            body = json.dumps({"passphrase": "wrong-r5-%03d" % index}).encode()
            request = ("POST /api/unlock HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nContent-Type: application/json\r\n"
                       "Content-Length: %d\r\n\r\n" % (self.host(), self.origin(), len(body))).encode() + body
            sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=15)
            try:
                barrier.wait()
                sock.sendall(request)
                chunks = []
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            finally:
                sock.close()
            status, headers, _ = split_response(b"".join(chunks))
            with results_lock:
                results.append((status, headers.get("retry-after")))

        with mock.patch.object(unlock_gate, "read_passphrase_hash_from_keychain", side_effect=slow_keychain_read):
            threads = [threading.Thread(target=guess, args=(index,)) for index in range(CONCURRENT_GUESSES)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(20)
        counts = collections.Counter(status for status, _ in results)
        self.assertEqual(dict(counts), {401: 4, 429: 36})
        self.assertTrue(all(retry_after for status, retry_after in results if status == 429))
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 4.0)
        self.assertEqual(len(reads), 4)   # every evaluated attempt still ran the full pipeline (#15)


class R5RotationTest(Round3Base):
    def test_r5_n24_a_failed_fresh_open_moves_nothing(self):
        guard = log_guard_module()
        with tempfile.TemporaryDirectory(prefix="r5-rotate-") as scratch:
            log_path = os.path.join(os.path.realpath(scratch), "webapp.err")
            log_fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            real_open = os.open

            def refuse_fresh_file(path, flags, mode=0o777, **kwargs):
                if str(path) != log_path and str(path).startswith(log_path):
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real_open(path, flags, mode, **kwargs)

            try:
                os.write(log_fd, b"x" * 2000)
                with mock.patch.object(guard.os, "open", side_effect=refuse_fresh_file):
                    for _ in range(3):
                        self.assertFalse(guard.rotate_log_fd_if_over_cap(log_fd, 1000, sibling_fds=()))
                        os.write(log_fd, b"y" * 10)
                self.assertEqual(sorted(os.listdir(scratch)), ["webapp.err"])
                self.assertEqual(guard.path_of_fd(log_fd), log_path)
                self.assertTrue(guard.rotate_log_fd_if_over_cap(log_fd, 1000, sibling_fds=()))
                self.assertEqual(sorted(os.listdir(scratch)), ["webapp.err", "webapp.err.1"])
            finally:
                os.close(log_fd)

    def test_r5_n27_the_rotated_generation_is_0600(self):
        guard = log_guard_module()
        with tempfile.TemporaryDirectory(prefix="r5-rotate-") as scratch:
            log_path = os.path.join(scratch, "webapp.err")
            previous_umask = os.umask(0o022)
            try:
                log_fd = os.open(log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)   # like launchd
            finally:
                os.umask(previous_umask)
            try:
                os.write(log_fd, b"x" * 2000)
                self.assertTrue(guard.rotate_log_fd_if_over_cap(log_fd, 1000, sibling_fds=()))
                for name in ("webapp.err", "webapp.err.1"):
                    self.assertEqual(stat.S_IMODE(os.stat(os.path.join(scratch, name)).st_mode), 0o600, name)
            finally:
                os.close(log_fd)


class R5OutcomeLogTest(Round3Base):
    def outcome_log(self):
        return Path(config.STATE_DIR) / "unlock-outcomes.log"

    def wrong_unlock(self):
        body = json.dumps({"passphrase": "wrong-r5-outcome"}).encode()
        sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
        try:
            sock.sendall(("POST /api/unlock HTTP/1.1\r\nHost: %s\r\nOrigin: %s\r\nContent-Type: application/json\r\n"
                          "Content-Length: %d\r\n\r\n" % (self.host(), self.origin(), len(body))).encode() + body)
            while sock.recv(65536):
                pass
        finally:
            sock.close()

    def test_r5_n26_unlock_outcomes_go_to_a_private_log(self):
        unlock_gate.reset_lockout()
        for _ in range(4):
            self.wrong_unlock()
        log_path = self.outcome_log()
        self.assertTrue(log_path.exists(), "no unlock outcome log")
        self.assertEqual(stat.S_IMODE(os.stat(log_path).st_mode), 0o600)
        text = log_path.read_text()
        for count in (1, 2, 3, 4):
            self.assertIn("failed unlock attempt (%d in a row)" % count, text)
        self.assertIn("lockout started", text)
        self.assertNotIn("wrong-r5-outcome", text)

    def test_r5_n26_a_symlink_in_place_of_the_outcome_log_is_refused(self):
        unlock_gate.reset_lockout()
        with tempfile.TemporaryDirectory(prefix="r5-target-") as scratch:
            target = Path(scratch) / "elsewhere.txt"
            target.write_text("")
            log_path = self.outcome_log()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(target), str(log_path))
            self.addCleanup(lambda: log_path.unlink() if log_path.is_symlink() else None)
            self.wrong_unlock()
            self.assertEqual(target.read_text(), "")
        self.assertTrue(any("unlock outcome log write failed" in record.getMessage() for record in self.records))


class R5N25LogHeadTest(Round3Base):
    def test_r5_n25_head_notices_an_in_place_rewrite_that_keeps_line_1(self):
        for _ in range(3):
            self.publish_lock_state("unlocked")
        head = chat_log_head.head_for(self.chat_dir)
        self.assertEqual(head.snapshot()["lock"], "unlocked")
        log_path = self.chat_dir / chat_event_log.LOG_FILENAME
        first_line = log_path.read_bytes().split(b"\n", 1)[0] + b"\n"
        rewritten = first_line + (json.dumps({"v": 1, "seq": 2, "ts": 3.0, "type": "notice", "origin": "webchat",
                                              "body": "q" * 400, "meta": {"lock": "locked"}}) + "\n").encode()
        with open(log_path, "r+b") as handle:   # same inode, same line 1, now longer
            handle.truncate(0)
            handle.write(rewritten)
        self.assertEqual(head.snapshot()["lock"], "locked")
