#!/usr/bin/env python3
"""Regression tests for the web app findings of security audit round 1 (one class per finding id).

Each test fails on the code the audit measured and passes after its fix:
- B1  /sandbox/* runs with a `sandbox` CSP and refuses non-iframe destinations; /raw/* serves nothing executable.
- S1  the push preview is linear time (the auditor's blank-line input, 50 KB and 512 KiB of newlines).
- S2  idle/stalled connections are dropped, a stalled unlock body is never a failed attempt, connections are capped.
- S3  a closed chat stream frees its slot within about a second.
- S4  no lock state in the log means locked for send (423).
- n2  lone surrogates and deep nesting are 400 (unlock keeps its uniform 401), never a traceback.
- n3  send, pause and unlock keep separate idempotency ledgers.
- n4  unknown methods and framework errors go through the Host check and carry the security headers.
- n5  push subscriptions only for known push-service hosts; push_send --url must be a '#' fragment.
Plus the `X-App-Page` page-identity header (contract 14).

Run: python3 -m pytest tests/test_chat_security_round1.py -q
"""

import http.client
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from test_chat_endpoints import ChatHttpTestBase  # noqa: E402

import chat_push_notifier  # noqa: E402
import chat_stream  # noqa: E402
import config  # noqa: E402
import push_send  # noqa: E402
import push_subscriptions  # noqa: E402
import server as server_module  # noqa: E402
import unlock_gate  # noqa: E402

SANDBOX_HTML = b"<html><body><script>document.title='x'</script></body></html>"


def raw_exchange(port, request_bytes, timeout=5.0, shutdown_write=False):
    """Send raw bytes, return everything the server sends back before closing."""
    sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    try:
        sock.sendall(request_bytes)
        if shutdown_write:
            sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            try:
                chunk = sock.recv(65536)
            except ConnectionResetError:
                return b"".join(chunks)   # a refused connection may reset after its response
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    finally:
        sock.close()


def split_response(raw):
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(": ")
        headers[name.lower()] = value
    return int(lines[0].split()[1]), headers, body


class R1B1SandboxTest(ChatHttpTestBase):
    def setUp(self):
        super().setUp()
        self.fx.workspace.write_library_file("creations", "page.html", SANDBOX_HTML.decode())

    def test_r1_b1_sandbox_csp_carries_the_sandbox_directive(self):
        status, headers, _ = self.get("/sandbox/library/creations/page.html", headers={"Sec-Fetch-Dest": "iframe"})
        self.assertEqual(status, 200)
        directives = [part.strip() for part in headers["Content-Security-Policy"].split(";")]
        self.assertIn("sandbox allow-scripts", directives)
        self.assertNotIn("allow-same-origin", headers["Content-Security-Policy"])

    def test_r1_b1_sandbox_refuses_non_iframe_destinations(self):
        for destination in ("document", "empty", "script", "worker"):
            status, _, body = self.get("/sandbox/library/creations/page.html", headers={"Sec-Fetch-Dest": destination})
            self.assertEqual(status, 403, destination)
            self.assertNotIn(b"<script>", body)
        self.assertEqual(self.get("/sandbox/library/creations/page.html")[0], 200)   # no fetch metadata (old browsers, curl)

    def test_r1_b1_raw_serves_nothing_executable(self):
        self.fx.workspace.write_library_file("creations", "image.svg", "<svg onload='x'/>")
        for name in ("page.html", "image.svg"):
            self.assertEqual(self.get("/raw/library/creations/" + name)[0], 404, name)
        executable_markers = ("html", "svg", "xml", "javascript", "ecmascript")
        for extension in config.ALLOWED_EXTENSIONS - config.HTML_EXTENSIONS:
            mime = config.MIME_TYPES.get(extension, "application/octet-stream")
            self.assertFalse(any(marker in mime for marker in executable_markers), (extension, mime))


class R1S1PreviewTimeTest(ChatHttpTestBase.__bases__[0]):
    """Pure-function timing; no server needed (base is unittest.TestCase via _HttpTestCaseBase's parent)."""

    def setUp(self):
        pass

    def tearDown(self):
        pass

    def test_r1_s1_preview_is_linear_time(self):
        inputs = [
            "```\n" + "\n" * 2200 + "```",          # the auditor's live input (18 s before the fix)
            "\n" * 50000,                            # 50 KB of newlines
            "```\n" + "\n" * (512 * 1024 - 8) + "```",  # the event-size cap
            "| a |\n" + "  \n" * 20000 + "|---|",
            "-" + " \n" * 30000 + "-",
        ]
        for text in inputs:
            started = time.perf_counter()
            preview = chat_push_notifier.markdown_to_preview(text)
            self.assertLess(time.perf_counter() - started, 0.25, repr(text[:20]))
            self.assertLessEqual(len(preview), chat_push_notifier.PREVIEW_MAX_CHARS)


class R1S2ConnectionTest(ChatHttpTestBase):
    def test_r1_s2_handler_ships_with_a_read_timeout(self):
        shipped_timeout = server_module.MineruRequestHandler.timeout
        self.assertIsNotNone(shipped_timeout)
        self.assertTrue(0 < shipped_timeout <= 30)
        self.assertLess(server_module.ThreadingHttpServer.max_concurrent_connections, 256)   # below the launchd fd limit

    def test_r1_s2_idle_connection_is_dropped_by_the_read_timeout(self):
        with mock.patch.object(server_module.MineruRequestHandler, "timeout", 0.5):
            sock = socket.create_connection(("127.0.0.1", self.fx.port), timeout=5)
            try:
                sock.sendall(b"GET /lock HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n" % self.fx.port)   # never finishes
                started = time.monotonic()
                while sock.recv(4096):
                    pass
                self.assertLess(time.monotonic() - started, 3.0)
            finally:
                sock.close()

    def test_r1_s2_short_unlock_body_is_400_and_not_a_failed_attempt(self):
        request = (b"POST /api/unlock HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nOrigin: http://127.0.0.1:%d\r\n"
                   b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{" % (self.fx.port, self.fx.port))
        status, headers, _ = split_response(raw_exchange(self.fx.port, request, shutdown_write=True))
        self.assertEqual(status, 400)
        self.assertIn("default-src", headers["content-security-policy"])
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 0.0)

    def test_r1_s2_stalled_unlock_body_is_not_a_failed_attempt(self):
        with mock.patch.object(server_module.MineruRequestHandler, "timeout", 0.5):
            request = (b"POST /api/unlock HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nOrigin: http://127.0.0.1:%d\r\n"
                       b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{" % (self.fx.port, self.fx.port))
            raw_exchange(self.fx.port, request)   # server gives up after its read timeout
        time.sleep(0.2)
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 0.0)

    def start_capped_server(self, cap):
        capped = server_module.ThreadingHttpServer(("127.0.0.1", 0), server_module.MineruRequestHandler)
        capped.connection_tracker.max_connections = cap
        port = capped.server_address[1]
        server_module.MineruRequestHandler.allowed_hosts = server_module.MineruRequestHandler.allowed_hosts | {
            "127.0.0.1:%d" % port}
        threading.Thread(target=capped.serve_forever, daemon=True).start()
        self.addCleanup(capped.server_close)
        self.addCleanup(capped.shutdown)
        return capped, port

    def test_r1_s2_full_table_of_anonymous_sockets_evicts_the_oldest(self):
        # Since r2 S6: a full table no longer refuses newcomers; it drops the oldest unauthenticated socket.
        _, port = self.start_capped_server(3)
        idle_sockets = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(3)]
        self.addCleanup(lambda: [idle.close() for idle in idle_sockets])
        time.sleep(0.2)
        status, _, _ = split_response(raw_exchange(port, b"GET /api/x HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % port))
        self.assertNotEqual(status, 503)
        self.assertEqual(idle_sockets[0].recv(10), b"")   # the oldest was shut down

    def test_r1_s2_table_full_of_owner_connections_gets_a_503(self):
        capped, port = self.start_capped_server(2)
        streams = []
        for _ in range(2):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("GET", "/api/chat/stream", headers={"Host": "127.0.0.1:%d" % port, "Cookie": self.cookie})
            response = connection.getresponse()
            response.fp.readline()
            streams.append((connection, response))
        try:
            status, headers, body = split_response(raw_exchange(port, b"GET /lock HTTP/1.1\r\nHost: x\r\n\r\n"))
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(body), {"error": "server busy"})
            self.assertEqual(headers["x-content-type-options"], "nosniff")
        finally:
            for connection, response in streams:
                response.close()
                connection.close()
        deadline = time.monotonic() + 3
        while chat_stream.STREAM_SLOTS.active_count and time.monotonic() < deadline:
            time.sleep(0.05)


class R1S3StreamDisconnectTest(ChatHttpTestBase):
    def test_r1_s3_closed_stream_frees_its_slot_within_a_second(self):
        connection = http.client.HTTPConnection("127.0.0.1", self.fx.port, timeout=5)
        connection.request("GET", "/api/chat/stream", headers={"Host": "127.0.0.1:%d" % self.fx.port, "Cookie": self.cookie})
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        response.fp.readline()
        self.assertEqual(chat_stream.STREAM_SLOTS.active_count, 1)
        response.close()
        connection.close()
        started = time.monotonic()
        while chat_stream.STREAM_SLOTS.active_count and time.monotonic() - started < 3:
            time.sleep(0.02)
        self.assertEqual(chat_stream.STREAM_SLOTS.active_count, 0)
        self.assertLess(time.monotonic() - started, 1.0)   # heartbeat is 15 s: freed by the disconnect probe


class R1S4UnknownLockTest(ChatHttpTestBase):
    def test_r1_s4_no_lock_event_means_locked_for_send(self):
        status, _, body = self.send("msg_unknown1", "my daemon passphrase typed in the composer")
        self.assertEqual((status, json.loads(body)), (423, {"error": "session_locked"}))
        self.assertEqual(self.log_events(), [])
        self.assertEqual(self.spool_files(), [])
        self.publish_lock_state("unlocked")
        self.assertEqual(self.send("msg_unknown1", "fine now")[0], 200)


class R1N2BadJsonTest(ChatHttpTestBase):
    def assert_no_traceback(self):
        self.assertFalse(any("crashed" in line or "Traceback" in line for line in self.log_lines))

    def test_r1_n2_lone_surrogates_are_400(self):
        self.publish_lock_state("unlocked")
        status, _, _ = self.post("/api/chat/send", raw_body=b'{"client_msg_id":"abcdefgh","text":"a\\ud800b"}')
        self.assertEqual(status, 400)
        status, _, _ = self.post("/api/chat/unlock", raw_body=b'{"client_msg_id":"abcdefgh","passphrase":"\\udfff"}')
        self.assertEqual(status, 400)
        self.assertEqual(self.spool_files(), [])
        self.assert_no_traceback()

    def test_r1_n2_deep_nesting_is_400(self):
        self.assertEqual(self.post("/api/chat/send", raw_body=b"[" * 15000)[0], 400)   # under the 16 KiB cap
        for path in ("/api/chat/pause", "/api/chat/presence"):
            self.assertEqual(self.post(path, raw_body=b"[" * 4000)[0], 400, path)      # under the 4 KiB cap
        self.assertEqual(self.post("/api/push/subscribe", raw_body=b"[" * 4000)[0], 400)
        self.assert_no_traceback()

    def test_r1_n2_unlock_keeps_its_uniform_failure(self):
        for body in (b"[" * 4000, b'{"passphrase":"\\ud800"}'):
            unlock_gate.reset_lockout()
            status, _, response_body = self.post("/api/unlock", raw_body=body, cookie=False)
            self.assertEqual((status, json.loads(response_body)), (401, {"error": "incorrect"}))
            self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 1.0)
        self.assert_no_traceback()


class R1N3SeparateLedgersTest(ChatHttpTestBase):
    def test_r1_n3_an_id_used_by_pause_or_unlock_does_not_swallow_a_send(self):
        self.publish_lock_state("unlocked")
        self.assertEqual(self.post("/api/chat/pause", {"client_msg_id": "shared_id1"})[0], 200)
        status, _, body = self.send("shared_id1", "real message")
        self.assertEqual((status, json.loads(body)["duplicate"], json.loads(body)["seq"]), (200, False, 2))
        status, _, body = self.post("/api/chat/unlock", {"client_msg_id": "shared_id1", "passphrase": "p"})
        self.assertEqual((status, json.loads(body)["duplicate"]), (200, False))
        kinds = sorted(json.loads(path.read_text())["kind"] for path in self.spool_files())
        self.assertEqual(kinds, ["pause", "text", "unlock"])


class R1N4FrameworkErrorsTest(ChatHttpTestBase):
    def test_r1_n4_unknown_methods_go_through_the_dispatcher(self):
        for method in ("PUT", "DELETE", "PATCH", "PROPFIND"):
            status, headers, body = self.fx.request(method, "/api/chat/send", extra_headers={"Cookie": self.cookie})
            self.assertEqual(status, 405, method)
            self.assertEqual(json.loads(body), {"error": "method not allowed"})
            self.assertIn("default-src", headers["Content-Security-Policy"])
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(self.fx.request(method, "/api/chat/send", host="evil.example")[0], 421, method)

    def test_r1_n4_framework_errors_are_json_with_security_headers(self):
        for raw_request, expected_status in ((b"GARBAGE\r\n\r\n", 400),
                                             (b"GET /" + b"a" * 70000 + b" HTTP/1.1\r\n\r\n", 414),
                                             (b"GET / HTTP/9.9\r\n\r\n", 505)):
            status, headers, body = split_response(raw_exchange(self.fx.port, raw_request))
            self.assertEqual(status, expected_status)
            self.assertTrue(headers["content-type"].startswith("application/json"))
            self.assertEqual(headers["x-content-type-options"], "nosniff")
            self.assertIn("default-src", headers["content-security-policy"])
            self.assertNotIn(b"GARBAGE", body)


class R1N5PushInputsTest(ChatHttpTestBase):
    GOOD_KEYS = {"p256dh": "B" * 87, "auth": "A" * 22}

    def setUp(self):
        super().setUp()
        # SUBSCRIPTIONS_PATH is bound at import from the operator's real state dir: point it at this test's.
        patcher = mock.patch.object(push_subscriptions, "SUBSCRIPTIONS_PATH",
                                    Path(self.chat_tmp.name) / "push-subscriptions.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_r1_n5_only_known_push_service_hosts(self):
        with mock.patch.dict(os.environ, {"MINERU_ALLOW_LOOPBACK_PUSH_ENDPOINTS": ""}):
            for good in ("https://web.push.apple.com/QaB", "https://fcm.googleapis.com/fcm/send/x",
                         "https://updates.push.services.mozilla.com/wpush/v2/x",
                         "https://wns2-par02p.notify.windows.com/w/?token=x"):
                self.assertTrue(push_subscriptions.is_valid_endpoint(good), good)
            for bad in ("https://127.0.0.1:8443/x", "https://169.254.169.254/x", "https://router.local/x",
                        "https://push.apple.com.evil.example/x", "https://evilpush.apple.com/x",
                        "https://user@web.push.apple.com/x", "https://web.push.apple.com:8443/x",
                        "https://fcm.googleapis.com.evil.example/x", "http://127.0.0.1:9/x"):
                self.assertFalse(push_subscriptions.is_valid_endpoint(bad), bad)
            status, _, _ = self.post("/api/push/subscribe", {"endpoint": "https://169.254.169.254/x", "keys": self.GOOD_KEYS})
            self.assertEqual(status, 400)
            self.assertEqual(push_subscriptions.load_subscriptions(), [])

    def test_r1_n5_push_send_url_must_be_a_fragment(self):
        self.assertEqual(push_send.parse_args(["--title", "t", "--body", "b", "--url", "#chat"]).url, "#chat")
        for bad_url in ("//evil.example/x", "javascript:alert(1)", "https://evil.example/", "/chat", "#a\nb"):
            with self.assertRaises(SystemExit):
                push_send.parse_args(["--title", "t", "--body", "b", "--url", bad_url])


class AppPageHeaderTest(ChatHttpTestBase):
    def test_r1_app_page_header_names_shell_and_lock(self):
        _, headers, _ = self.fx.request("GET", "/", extra_headers={"Accept": "text/html"})   # locked: lock page at "/"
        self.assertEqual(headers["X-App-Page"], "lock")
        _, headers, _ = self.fx.request("GET", "/lock", extra_headers={"Accept": "text/html"})
        self.assertEqual(headers["X-App-Page"], "lock")
        _, headers, _ = self.get("/", headers={"Accept": "text/html"})
        self.assertEqual(headers["X-App-Page"], "shell")
        _, headers, _ = self.get("/static/css/tokens.css")
        self.assertNotIn("X-App-Page", headers)
