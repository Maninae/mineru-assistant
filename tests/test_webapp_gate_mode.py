#!/usr/bin/env python3
"""`MINERU_WEBAPP_PASSPHRASE_GATE` (app/webapp_gate_mode.py): passphrase off, chat on (contracts #12, #14, #19, #10a).

Real dispatcher (test_chat_endpoints.ChatHttpTestBase), the mode pinned per test:

- `off`: chat routes answer without a cookie; no Keychain call ever; `/api/unlock`
  and `/lock` are 404; the shell and chat responses say `X-App-Gate: off`.
- `auto` with no hash (option A): chat stays the unknown-route 404.
- `on` with no hash: fails closed (gate on, every chat request 401).
- startup refuses gate-off with a non-ts.net served name.
- the owner bit (connection hygiene) and that a login value never reaches a log.

Run: python3 -m pytest tests/test_webapp_gate_mode.py -q
"""

import json
import logging
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_endpoints import CHAT_ROUTES, ChatHttpTestBase  # noqa: E402

import server  # noqa: E402
import unlock_gate  # noqa: E402
import webapp_gate_mode  # noqa: E402

LOGIN_VALUE = "zz-owner-login-7712@example.test"


def raise_if_called():
    raise AssertionError("the Keychain must not be read with the gate off")


class GateModeParseTest(ChatHttpTestBase):
    def tearDown(self):
        webapp_gate_mode.set_mode(None)
        super().tearDown()

    def test_parse_values(self):
        self.assertEqual(webapp_gate_mode.parse_gate_mode(None), "auto")
        self.assertEqual(webapp_gate_mode.parse_gate_mode(" OFF "), "off")
        self.assertEqual(webapp_gate_mode.parse_gate_mode("on"), "on")
        self.assertEqual(webapp_gate_mode.parse_gate_mode("nope"), "auto")

    def test_env_is_read_once(self):
        webapp_gate_mode.set_mode(None)
        with mock.patch.dict("os.environ", {webapp_gate_mode.GATE_MODE_ENV: "off"}):
            self.assertEqual(webapp_gate_mode.configured_mode(), "off")
        with mock.patch.dict("os.environ", {webapp_gate_mode.GATE_MODE_ENV: "on"}):
            self.assertEqual(webapp_gate_mode.configured_mode(), "off")   # fixed for the process

    def test_ts_net_guard(self):
        bad = webapp_gate_mode.non_tailnet_served_names
        self.assertEqual(bad("", set()), [])
        self.assertEqual(bad("mineru.tail1.ts.net", {"box.tail1.ts.net:8443", "box.tail1.ts.net"}), [])
        self.assertEqual(bad("mineru.example.com", set()), ["mineru.example.com"])
        self.assertEqual(sorted(bad("", {"ts.net", "evil.ts.net.example.com:443"})),
                         ["evil.ts.net.example.com:443", "ts.net"])

    def test_owner_bit_rules(self):
        owner = webapp_gate_mode.request_is_owner_without_gate
        self.assertTrue(owner({"Tailscale-User-Login": LOGIN_VALUE}, "box.tail1.ts.net"))
        self.assertFalse(owner({"Tailscale-User-Login": "  "}, "box.tail1.ts.net"))
        self.assertFalse(owner({}, "box.tail1.ts.net:8443"))
        self.assertTrue(owner({}, "127.0.0.1:5195"))
        self.assertTrue(owner({}, "localhost"))
        self.assertFalse(owner({}, "127.0.0.2:5195"))


class GateOffChatTest(ChatHttpTestBase):
    """Gate off by config: chat works with no cookie and the Keychain is never read."""

    def setUp(self):
        super().setUp()
        webapp_gate_mode.set_mode("off")
        unlock_gate.GATE_ENABLED_CACHE = None
        patcher = mock.patch.object(unlock_gate, "read_passphrase_hash_from_keychain", raise_if_called)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertFalse(unlock_gate.probe_gate_at_startup())

    def tearDown(self):
        webapp_gate_mode.set_mode(None)
        super().tearDown()

    def test_history_route_answers_without_a_cookie(self):
        import chat_history_endpoint
        chat_history_endpoint.HISTORY_LIMITER.reset()
        with mock.patch.object(chat_history_endpoint, "CHAT_DIR", self.chat_dir):
            status, headers, body = self.get("/api/chat/history?before_seq=1", cookie=False)
        self.assertEqual(status, 200)
        self.assertIn("no-store", headers.get("Cache-Control", ""))
        self.assertEqual(json.loads(body)["items"], [])

    def test_probe_logs_off(self):
        self.assertTrue(any("OFF by config" in line for line in self.log_lines))

    def test_chat_routes_answer_without_a_cookie(self):
        self.publish_lock_state("unlocked")
        status, headers, body = self.get("/api/chat/events?tail=5", cookie=False)
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["gate"], "off")
        self.assertRegex(data["log_id"], r"^[0-9a-f]{16}$")
        self.assertEqual(headers["X-App-Gate"], "off")
        self.assertRegex(headers["X-App-Build"], r"^[0-9a-f]{16}$")
        status, _, body = self.send("gateoff01", cookie=False)
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.user_msg_events()), 1)
        self.assertEqual(len(self.spool_files()), 1)

    def test_is_gate_enabled_stays_false_even_with_a_stale_cache(self):
        unlock_gate.GATE_ENABLED_CACHE = True
        self.assertFalse(unlock_gate.is_gate_enabled())
        self.assertTrue(unlock_gate.chat_allowed())

    def test_unlock_and_lock_routes_are_404(self):
        unknown_status, _, unknown_body = self.fx.request("GET", "/api/does-not-exist")
        status, _, body = self.fx.request("GET", "/lock", extra_headers={"Accept": "text/html"})
        self.assertEqual((status, body), (unknown_status, unknown_body))
        status, _, _ = self.post("/api/unlock", {"passphrase": "x"}, cookie=False)
        self.assertEqual(status, 404)

    def test_root_is_the_shell_and_says_gate_off(self):
        status, headers, body = self.fx.request("GET", "/", extra_headers={"Accept": "text/html"})
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-App-Page"], "shell")
        self.assertEqual(headers["X-App-Gate"], "off")
        self.assertIn(b'id="chat-view"', body)

    def test_owner_header_value_never_logged(self):
        self.get("/api/chat/events?tail=1", cookie=False, headers={"Tailscale-User-Login": LOGIN_VALUE})
        self.fx.request("GET", "/api/nope", extra_headers={"Tailscale-User-Login": LOGIN_VALUE})
        self.assertFalse(any(LOGIN_VALUE in line for line in self.log_lines))

    def test_background_services_start(self):
        with mock.patch.object(server.chat_endpoints, "seed_idempotency_ledger") as seed, \
                mock.patch.object(server.chat_push_notifier, "start_chat_push_notifier"), \
                mock.patch.object(server.chat_media_retention, "start_media_retention"):
            self.assertTrue(server.start_chat_services(unlock_gate.chat_allowed()))
            self.assertEqual(seed.call_count, 1)


class GateAutoWithoutHashTest(ChatHttpTestBase):
    def setUp(self):
        super().setUp()
        webapp_gate_mode.set_mode("auto")
        unlock_gate.GATE_ENABLED_CACHE = False

    def tearDown(self):
        webapp_gate_mode.set_mode(None)
        super().tearDown()

    def test_chat_is_the_unknown_route(self):
        self.assertFalse(unlock_gate.chat_allowed())
        unknown_status, _, unknown_body = self.fx.request("GET", "/api/does-not-exist")
        for method, path in CHAT_ROUTES:
            status, _, body = self.fx.request(method, path, body=b"{}" if method == "POST" else None,
                                              extra_headers={"Content-Type": "application/json", "Origin": self.origin()})
            self.assertEqual((status, body), (unknown_status, unknown_body), path)


class GateOnWithoutHashTest(ChatHttpTestBase):
    def setUp(self):
        super().setUp()
        webapp_gate_mode.set_mode("on")
        unlock_gate.GATE_ENABLED_CACHE = None
        patcher = mock.patch.object(unlock_gate, "read_passphrase_hash_from_keychain", lambda: None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        webapp_gate_mode.set_mode(None)
        super().tearDown()

    def test_fails_closed(self):
        self.assertTrue(unlock_gate.probe_gate_at_startup())
        self.assertTrue(any("failing closed" in line for line in self.log_lines))
        status, _, _ = self.get("/api/chat/events?tail=1", cookie=False)
        self.assertEqual(status, 401)
        status, _, _ = self.post("/api/unlock", {"passphrase": "anything"}, cookie=False)
        self.assertEqual(status, 401)   # no hash: no passphrase can match


class StartupGuardTest(ChatHttpTestBase):
    def tearDown(self):
        webapp_gate_mode.set_mode(None)
        super().tearDown()

    def test_gate_off_refuses_a_public_served_name(self):
        webapp_gate_mode.set_mode("off")
        with mock.patch.object(server, "TAILNET_HOSTNAME", "mineru.example.com"), \
                mock.patch.object(server, "ThreadingHttpServer") as http_server, \
                mock.patch.object(server, "start_chat_services") as services:
            self.assertEqual(server.main(["--port", "0"]), 2)
            http_server.assert_not_called()
            services.assert_not_called()

    def test_gate_off_refuses_a_public_extra_serve_name(self):
        webapp_gate_mode.set_mode("off")
        with mock.patch.object(server, "TAILNET_HOSTNAME", ""), \
                mock.patch.object(server, "SERVE_HOSTNAMES", {"box.tail1.ts.net", "app.example.org:443"}), \
                mock.patch.object(server, "ThreadingHttpServer") as http_server:
            self.assertEqual(server.main(["--port", "0"]), 2)
            http_server.assert_not_called()


class OwnerConnectionTest(ChatHttpTestBase):
    """With the gate off the owner bit comes from the tailscale login header (never authentication)."""

    def tearDown(self):
        webapp_gate_mode.set_mode(None)
        super().tearDown()

    def test_dispatcher_marks_owner_from_header(self):
        webapp_gate_mode.set_mode("off")
        unlock_gate.GATE_ENABLED_CACHE = False
        seen = []
        original = server.MineruRequestHandler.dispatch

        def spy(handler_self, method):
            original(handler_self, method)
            seen.append(getattr(handler_self, "request_is_owner", None))

        with mock.patch.object(server.MineruRequestHandler, "dispatch", spy):
            self.fx.request("GET", "/api/feeds", extra_headers={"Tailscale-User-Login": LOGIN_VALUE})
        self.assertEqual(seen, [True])


class GateOffFunnelGuardTest(ChatHttpTestBase):
    """Gate off: only a tailnet user device (`Tailscale-User-Login`) or a direct loopback connection gets in.

    Funnel (public) traffic carries no identity header, so it is refused even on a `.ts.net` Host.
    """

    TAILNET_HOST = "audit-box.tailabc.ts.net"

    def setUp(self):
        super().setUp()
        webapp_gate_mode.set_mode("off")
        unlock_gate.GATE_ENABLED_CACHE = None
        patcher = mock.patch.object(unlock_gate, "read_passphrase_hash_from_keychain", raise_if_called)
        patcher.start()
        self.addCleanup(patcher.stop)
        hosts = set(server.MineruRequestHandler.allowed_hosts)
        server.MineruRequestHandler.allowed_hosts = hosts | {self.TAILNET_HOST}
        self.addCleanup(setattr, server.MineruRequestHandler, "allowed_hosts", hosts)
        self.publish_lock_state("unlocked")

    def tearDown(self):
        webapp_gate_mode.set_mode(None)
        super().tearDown()

    def tailnet_request(self, method, path, headers=None, body=None):
        merged = {"X-Forwarded-For": "100.64.0.9"}
        merged.update(headers or {})
        return self.fx.request(method, path, host=self.TAILNET_HOST, body=body, extra_headers=merged)

    def test_tailnet_host_without_login_is_refused(self):
        unknown_status, _, unknown_body = self.fx.request("GET", "/api/does-not-exist")
        for path in ("/", "/api/chat/events?tail=1", "/api/feeds", "/static/js/chat.js", "/sw.js"):
            status, _, body = self.tailnet_request("GET", path, headers={"Accept": "text/html"})
            self.assertEqual((status, body), (unknown_status, unknown_body), path)
        status, _, _ = self.tailnet_request("POST", "/api/chat/send",
                                            headers={"Content-Type": "application/json",
                                                     "Origin": "https://" + self.TAILNET_HOST},
                                            body=json.dumps({"client_msg_id": "funnel001", "text": "hi"}).encode())
        self.assertEqual(status, 404)
        self.assertEqual(self.user_msg_events(), [])
        self.assertTrue(any("no tailnet login" in line for line in self.log_lines))

    def test_tailnet_host_with_login_is_admitted(self):
        status, _, body = self.tailnet_request("GET", "/api/chat/events?tail=1",
                                               headers={"Tailscale-User-Login": LOGIN_VALUE})
        self.assertEqual(status, 200, body)
        self.assertFalse(any(LOGIN_VALUE in line for line in self.log_lines))

    def test_loopback_host_through_a_proxy_is_refused(self):
        # A Funnel client can put any Host it likes; serve still sets X-Forwarded-For.
        status, _, _ = self.fx.request("GET", "/api/chat/events?tail=1",
                                       extra_headers={"X-Forwarded-For": "203.0.113.7"})
        self.assertEqual(status, 404)

    def test_direct_loopback_is_admitted(self):
        status, _, _ = self.get("/api/chat/events?tail=1", cookie=False)
        self.assertEqual(status, 200)

    def test_secret_routes_keep_their_own_guard(self):
        status, _, _ = self.tailnet_request("GET", "/secret", headers={"Accept": "text/html"})
        self.assertNotEqual(status, 404)

    def test_guard_rules(self):
        admitted = webapp_gate_mode.request_admitted_without_gate
        self.assertTrue(admitted({"Tailscale-User-Login": LOGIN_VALUE}, "box.tail1.ts.net", "/"))
        self.assertFalse(admitted({}, "box.tail1.ts.net", "/"))
        self.assertFalse(admitted({"Tailscale-User-Login": " "}, "box.tail1.ts.net", "/api/chat/send"))
        self.assertTrue(admitted({}, "127.0.0.1:5195", "/"))
        self.assertFalse(admitted({"X-Forwarded-For": "1.2.3.4"}, "127.0.0.1:5195", "/"))
        for path in ("/secret", "/secret/", "/api/secret/check", "/api/secret/store", "/static/secret/secret.js"):
            self.assertTrue(admitted({}, "box.tail1.ts.net", path), path)
        self.assertFalse(admitted({}, "box.tail1.ts.net", "/secretx"))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    import unittest
    unittest.main()
