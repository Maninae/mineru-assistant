#!/usr/bin/env python3
"""Regression tests for the web app findings of security audit round 2 (test_r2_<id>_...).

- S6  whole-request deadlines (headers, body), a cap on cookie-less concurrent body reads,
      and the owner keeps working while cookie-less sockets flood the connection table.
- S7  control characters in library/raw/sandbox paths are 404, Content-Disposition is
      sanitized (RFC 5987), and no response is ever written with CR/LF in a header.
- Log lock timeout: a held event-log lock makes send 503 {"error":"chat busy"} + Retry-After 1;
  reads and streams keep working.
- n8  any present-but-unknown `meta.lock` counts as locked (no 500 on a dict value).
- n9  the log head starts over when the log is replaced by one with a lower highest seq.
- n12 HTTP/0.9 request lines are refused.
- n13 connection resets log one line; request-line logging escapes control characters.

Run: python3 -m pytest tests/test_chat_security_round2.py -q
"""

import fcntl
import http.client
import json
import logging
import os
import socket
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_endpoints import ChatHttpTestBase  # noqa: E402
from test_chat_security_round1 import raw_exchange, split_response  # noqa: E402

import bounded_http_server  # noqa: E402
import chat_log_head  # noqa: E402
import chat_stream  # noqa: E402
import server as server_module  # noqa: E402
import unlock_gate  # noqa: E402
from lib import chat_event_log  # noqa: E402


def without_log_id(snapshot):
    """The head snapshot minus `log_id` (asserted in test_chat_endpoints.EventsIdentityTest)."""
    return {key: value for key, value in snapshot.items() if key != "log_id"}


# The auditor's file names (probe_split_seed.py), plus a tab and DEL.
HOSTILE_NAMES = [
    ("reports", "notes\r\n\r\n.txt"),
    ("reports", "r\r\nRefresh: 0;url=https:evil.example?from=.txt"),
    ("reports", "c\r\nSet-Cookie: mineru_unlock=attacker-fixed-value; Max-Age=600;.txt"),
    ("creations", "page\r\n\r\n.html"),
    ("reports", "tab\there.txt"),
    ("reports", "del\x7fname.md"),
]


def wait_until_closed(sock, limit_seconds):
    """Seconds until the server closes `sock` (reads until EOF/reset), or None past the limit."""
    started = time.monotonic()
    sock.settimeout(0.2)
    while time.monotonic() - started < limit_seconds:
        try:
            if sock.recv(4096) == b"":
                return time.monotonic() - started
        except socket.timeout:
            continue
        except OSError:
            return time.monotonic() - started
    return None


class Round2Base(ChatHttpTestBase):
    def unlock_head(self, content_length=100, first_body=b"{"):
        return (b"POST /api/unlock HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nOrigin: http://127.0.0.1:%d\r\n"
                b"Content-Type: application/json\r\nContent-Length: %d\r\n\r\n%s"
                % (self.fx.port, self.fx.port, content_length, first_body))

    def owner_get(self, path, port=None):
        port = port or self.fx.port
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("GET", path, headers={"Host": "127.0.0.1:%d" % port, "Cookie": self.cookie})
            response = connection.getresponse()
            response.read()
            return response.status
        finally:
            connection.close()


class R2S6DeadlineTest(Round2Base):
    def test_r2_s6_shipped_deadlines_and_caps(self):
        self.assertLessEqual(bounded_http_server.HEADER_DEADLINE_SECONDS, 5)
        self.assertLessEqual(bounded_http_server.BODY_DEADLINE_SECONDS, 10)
        self.assertLessEqual(bounded_http_server.MAX_ANONYMOUS_BODY_READS, 8)
        self.assertGreaterEqual(bounded_http_server.MAX_ANONYMOUS_BODY_READS, 1)

    def test_r2_s6_trickled_headers_hit_a_whole_request_deadline(self):
        with mock.patch.object(bounded_http_server, "HEADER_DEADLINE_SECONDS", 1.0):
            sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
            self.addCleanup(sock.close)
            sock.sendall(b"GET /lock HTTP/1.1\r\nX-A: ")

            def trickle():
                for _ in range(20):
                    try:
                        sock.send(b"a")
                    except OSError:
                        return
                    time.sleep(0.2)   # far inside the 15 s per-recv timeout

            threading.Thread(target=trickle, daemon=True).start()
            closed_after = wait_until_closed(sock, 4.0)
        self.assertIsNotNone(closed_after)
        self.assertLess(closed_after, 2.5)

    def test_r2_s6_trickled_body_hits_its_deadline_and_is_not_a_failed_unlock(self):
        with mock.patch.object(bounded_http_server, "BODY_DEADLINE_SECONDS", 1.0):
            sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
            self.addCleanup(sock.close)
            sock.sendall(self.unlock_head(4096))

            def trickle():
                for _ in range(30):
                    try:
                        sock.send(b" ")
                    except OSError:
                        return
                    time.sleep(0.2)

            threading.Thread(target=trickle, daemon=True).start()
            closed_after = wait_until_closed(sock, 5.0)
        self.assertIsNotNone(closed_after)
        self.assertLess(closed_after, 3.0)
        time.sleep(0.2)
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 0.0)

    def test_r2_s6_cookieless_body_reads_are_capped_but_the_owner_is_not(self):
        held = []
        self.addCleanup(lambda: [sock.close() for sock in held])
        for _ in range(bounded_http_server.MAX_ANONYMOUS_BODY_READS):
            sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
            sock.sendall(self.unlock_head())   # one byte in, body never completes: holds a slot
            held.append(sock)
        time.sleep(0.3)
        # A complete cookie-less unlock body needs no slot: it is handled (401 here, no passphrase), never 503.
        status, _, body = split_response(raw_exchange(self.fx.port, self.unlock_head(2, b"{}")))
        self.assertEqual((status, json.loads(body)), (401, {"error": "incorrect"}))
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 1.0)   # the stalled ones count nothing
        # A 5th stalled cookie-less body still finds every slot taken.
        status, headers, body = split_response(raw_exchange(self.fx.port, self.unlock_head()))
        self.assertEqual((status, json.loads(body)), (503, {"error": "server busy"}))
        self.assertEqual(headers["retry-after"], "1")
        self.publish_lock_state("unlocked")
        self.assertEqual(self.send("owner_msg_01", "still works")[0], 200)   # owner POST with a body
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 1.0)


class R2S6FloodTest(Round2Base):
    """The auditor's idle / trickle / body floods against a small table: the owner keeps working."""

    def start_capped_server(self, cap):
        capped = server_module.ThreadingHttpServer(("127.0.0.1", 0), server_module.MineruRequestHandler)
        capped.connection_tracker.max_connections = cap
        port = capped.server_address[1]
        server_module.MineruRequestHandler.allowed_hosts = server_module.MineruRequestHandler.allowed_hosts | {
            "127.0.0.1:%d" % port}
        # The flood's unlock POSTs must pass the Origin guard, so they really hold body reads.
        server_module.MineruRequestHandler.allowed_origins = server_module.MineruRequestHandler.allowed_origins | {
            "http://127.0.0.1:%d" % port}
        threading.Thread(target=capped.serve_forever, daemon=True).start()
        self.addCleanup(capped.server_close)
        self.addCleanup(capped.shutdown)
        return port

    def flood(self, port, mode, sockets_wanted, stop_event):
        held = []
        while not stop_event.is_set():
            while len(held) < sockets_wanted:
                try:
                    sock = socket.create_connection(("127.0.0.1", port), timeout=2)
                    sock.setblocking(False)
                    if mode == "body":
                        sock.sendall(self.unlock_head(4096).replace(b"127.0.0.1:%d" % self.fx.port, b"127.0.0.1:%d" % port))
                    elif mode == "trickle":
                        sock.sendall(b"GET /lock HTTP/1.1\r\nX-A: ")
                    held.append(sock)
                except OSError:
                    break
            alive = []
            for sock in held:
                try:
                    if sock.recv(4096) == b"":
                        sock.close()
                        continue
                except BlockingIOError:
                    pass
                except OSError:
                    sock.close()
                    continue
                alive.append(sock)
            held = alive
            if mode in ("trickle", "body"):
                for sock in held:
                    try:
                        sock.send(b"a")
                    except OSError:
                        pass
            time.sleep(0.05)
        for sock in held:
            sock.close()

    def run_flood(self, mode):
        port = self.start_capped_server(8)
        stop_event = threading.Event()
        attacker = threading.Thread(target=self.flood, args=(port, mode, 16, stop_event), daemon=True)
        attacker.start()
        self.addCleanup(attacker.join, 3)
        self.addCleanup(stop_event.set)
        time.sleep(0.5)
        statuses = []
        for _ in range(8):
            try:
                statuses.append(self.owner_get("/api/chat/events?tail=1", port))
            except OSError as request_error:
                statuses.append(type(request_error).__name__)
            time.sleep(0.15)
        stream = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        stream.request("GET", "/api/chat/stream", headers={"Host": "127.0.0.1:%d" % port, "Cookie": self.cookie})
        response = stream.getresponse()
        self.assertEqual(response.status, 200)
        response.fp.readline()
        time.sleep(1.0)   # the flood keeps evicting; the owner's stream must survive it
        self.assertEqual(response.fp.readline(), b"\n")
        self.assertEqual(response.fp.readline(), b"event: hello\n")
        response.close()
        stream.close()
        stop_event.set()
        deadline = time.monotonic() + 3
        while chat_stream.STREAM_SLOTS.active_count and time.monotonic() < deadline:
            time.sleep(0.05)
        return statuses

    def test_r2_s6_owner_survives_an_idle_flood(self):
        self.assertEqual(self.run_flood("idle"), [200] * 8)

    def test_r2_s6_owner_survives_a_trickle_flood(self):
        self.assertEqual(self.run_flood("trickle"), [200] * 8)

    def test_r2_s6_owner_survives_a_body_flood(self):
        self.assertEqual(self.run_flood("body"), [200] * 8)


class R2LogLockTimeoutTest(Round2Base):
    def test_r2_log_lock_timeout_makes_send_503_chat_busy(self):
        self.publish_lock_state("unlocked")
        lock_fd = os.open(str(self.chat_dir / chat_event_log.LOCK_FILENAME), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock_fd)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)   # another writer holds the log lock past the 2 s wait
        try:
            status, headers, body = self.send("busy_msg_01", "hello")
            self.assertEqual((status, json.loads(body)), (503, {"error": "chat busy"}))
            self.assertEqual(headers["Retry-After"], "1")
            self.assertEqual(self.spool_files(), [])
            self.assertEqual(self.get("/api/chat/events?tail=5")[0], 200)   # readers never take the lock
            self.assertEqual(self.post("/api/chat/pause", {"client_msg_id": "busy_pause1"})[0], 200)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        status, _, body = self.send("busy_msg_01", "hello")   # the client's retry with the same id
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, False))
        self.assertEqual(len(self.user_msg_events()), 1)


class R2S7FileNameTest(Round2Base):
    def setUp(self):
        super().setUp()
        for source, name in HOSTILE_NAMES:
            self.fx.workspace.write_library_file(source, name, "<p>x</p>" if name.endswith(".html") else "x")

    def test_r2_s7_control_characters_in_paths_are_404(self):
        for source, name in HOSTILE_NAMES:
            quoted = urllib.parse.quote(name, safe="")
            route = "sandbox" if name.endswith(".html") else "raw"
            raw = raw_exchange(self.fx.port, (
                "GET /%s/library/%s/%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nCookie: %s\r\nSec-Fetch-Dest: iframe\r\n\r\n"
                % (route, source, quoted, self.fx.port, self.cookie)).encode())
            status, headers, _ = split_response(raw)
            self.assertEqual(status, 404, repr(name))
            self.assertNotIn("refresh", headers)
            self.assertNotIn("set-cookie", headers)
            self.assertIn("content-security-policy", headers)
            self.assertEqual(self.get("/api/library/%s/%s" % (source, quoted))[0], 404, repr(name))
        self.assertEqual(self.get("/api/library/reports")[0], 200)   # the listing still works

    def test_r2_s7_content_disposition_is_sanitized(self):
        self.fx.workspace.write_library_file("reports", 'r\u00e9sum\u00e9 "q";x.txt', "x")
        status, headers, _ = self.get("/raw/library/reports/" + urllib.parse.quote('r\u00e9sum\u00e9 "q";x.txt', safe=""))
        self.assertEqual(status, 200)
        disposition = headers["Content-Disposition"]
        self.assertTrue(disposition.startswith('inline; filename="r_sum_ _q__x.txt"; filename*=UTF-8\'\''))
        self.assertEqual(urllib.parse.unquote(disposition.split("''", 1)[1]), 'r\u00e9sum\u00e9 "q";x.txt')

    def test_r2_s7_write_response_refuses_crlf_in_any_header(self):
        def handler_with_injected_header(_match, _query):
            return 200, {"Content-Type": "text/plain", "X-Name": "a\r\nSet-Cookie: x=1", "Content-Length": "2"}, b"ok"

        routes = [(method, pattern, handler_with_injected_header if handler.__name__ == "handle_pulse" else handler, body)
                  for method, pattern, handler, body in server_module.ROUTES]
        with mock.patch.object(server_module, "ROUTES", routes):
            raw = raw_exchange(self.fx.port, ("GET /api/pulse HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nCookie: %s\r\n\r\n"
                                              % (self.fx.port, self.cookie)).encode())
        status, headers, body = split_response(raw)
        self.assertEqual((status, json.loads(body)), (500, {"error": "internal error"}))
        self.assertNotIn("set-cookie", headers)
        self.assertNotIn("x-name", headers)
        self.assertTrue(any("HeaderInjectionRefused" in line for line in self.log_lines))


class R2N8MalformedLockTest(Round2Base):
    def test_r2_n8_unknown_lock_values_count_as_locked(self):
        self.publish_lock_state("unlocked")
        for bad_value in ({"x": 1}, ["locked"], "LOCKED", "", None, 3):
            chat_event_log.append_event(self.chat_dir, "notice", "webchat", meta={"lock": bad_value})
            status, _, body = self.get("/api/chat/events?tail=1")
            self.assertEqual((status, json.loads(body)["lock"]), (200, "locked"), repr(bad_value))
            self.assertEqual(self.send("msg_n8_%04d" % len(repr(bad_value)), "x")[0], 423, repr(bad_value))
            self.publish_lock_state("unlocked")
        chat_event_log.append_event(self.chat_dir, "notice", "webchat", meta={"level": "info"})   # no lock key: no change
        self.assertEqual(json.loads(self.get("/api/chat/events?tail=1")[2])["lock"], "unlocked")


class R2N9RollbackTest(Round2Base):
    def test_r2_n9_head_starts_over_after_a_log_rollback(self):
        for _ in range(5):
            self.publish_lock_state("unlocked")
        head = chat_log_head.head_for(self.chat_dir)
        self.assertEqual(without_log_id(head.snapshot()), {"last_seq": 5, "lock": "unlocked"})
        replacement = self.chat_dir / "replacement.jsonl"
        replacement.write_text(json.dumps({"v": 1, "seq": 1, "ts": 1.0, "type": "notice", "origin": "webchat",
                                           "meta": {"lock": "locked"}}) + "\n")
        os.chmod(replacement, 0o600)
        os.replace(replacement, self.chat_dir / chat_event_log.LOG_FILENAME)
        (self.chat_dir / chat_event_log.SEQ_FILENAME).write_text("1")
        self.assertEqual(without_log_id(head.snapshot()), {"last_seq": 1, "lock": "locked"})
        self.publish_lock_state("unlocked")
        self.assertEqual(without_log_id(head.snapshot()), {"last_seq": 2, "lock": "unlocked"})


class R2N12Http09Test(Round2Base):
    def test_r2_n12_http09_request_lines_are_refused(self):
        status, headers, body = split_response(raw_exchange(self.fx.port, b"GET /lock\r\n"))
        self.assertEqual(status, 400)
        self.assertIn("content-security-policy", headers)
        self.assertEqual(json.loads(body), {"error": "bad request"})


class R2N13LoggingTest(Round2Base):
    def test_r2_n13_request_line_logging_escapes_control_characters(self):
        raw_exchange(self.fx.port, b"GET /\x1b[31mred\x07 HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % self.fx.port)
        time.sleep(0.2)
        request_lines = [line for line in self.log_lines if "red" in line]
        self.assertTrue(request_lines)
        self.assertTrue(all("\x1b" not in line and "\x07" not in line for line in request_lines))
        self.assertTrue(any("\\x1b" in line for line in request_lines))

    def test_r2_n13_connection_resets_log_one_line_without_a_traceback(self):
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        capture = Capture()
        logging.getLogger("bounded_http_server").addHandler(capture)
        self.addCleanup(logging.getLogger("bounded_http_server").removeHandler, capture)
        for error in (ConnectionResetError(54, "reset"), BrokenPipeError(32, "pipe"), socket.timeout("timed out")):
            try:
                raise error
            except OSError:
                self.fx.httpd.handle_error(None, ("127.0.0.1", 1))
        self.assertEqual(len(records), 3)
        self.assertTrue(all(record.exc_info is None and "ended early" in record.getMessage() for record in records))
