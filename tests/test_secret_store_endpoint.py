#!/usr/bin/env python3
"""HTTP tests for the /secret store routes against the real dispatcher (app/secret_store_endpoint.py).

Uses test_http_security.HttpServerFixture (real ThreadingHttpServer, gate OFF) with a tempdir token store,
a recording fake Keychain writer, and a recording notifier, so nothing touches the Keychain or Telegram.

Covers: the form page's headers and contents, check (non-consuming) and store status codes, replay,
expiry, wrong tokens indistinguishable from unknown routes, Origin required / allowlisted, content-type,
body cap, value/note validation (token survives), one-trailing-newline strip, write failure keeps the
token, notifier argv, lockout notice, log and response silence about the value, and the routes staying
behind the passphrase gate when it is on.

Run: /usr/bin/python3 -m pytest tests/test_secret_store_endpoint.py -q
"""

import json
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_http_security import _HttpTestCaseBase  # noqa: E402

import secret_store_endpoint  # noqa: E402
import server as server_module  # noqa: E402
from lib.secret_tokens import BAD_TOKEN_LIMIT, BLOCK_SECONDS, TOKEN_TTL_SECONDS, SecretTokenStore  # noqa: E402

DUMMY_VALUE = "ZZDUMMY-9931-value"
DUMMY_NOTE = "kept in the blue folder"


class FakeClock:
    def __init__(self) -> None:
        self.now = 2_000_000.0

    def __call__(self) -> float:
        return self.now


class SecretEndpointTestBase(_HttpTestCaseBase):
    def setUp(self):
        super().setUp()
        self.token_dir = tempfile.TemporaryDirectory()
        self.clock = FakeClock()
        self.store = SecretTokenStore(Path(self.token_dir.name) / "secret-command", clock=self.clock)
        self.writes = []
        self.write_result = True
        self.notices = []
        self.log_lines = []
        patches = [
            mock.patch.object(secret_store_endpoint, "TOKEN_STORE", self.store),
            mock.patch.object(secret_store_endpoint.secret_keychain_writer, "write_secret_to_keychain", self.fake_write),
            mock.patch.object(secret_store_endpoint, "spawn_notifier", self.notices.append),
            # Never call the real Tailscale CLI from unit tests: each address is its own device.
            mock.patch.object(secret_store_endpoint, "resolve_device",
                              lambda ip: secret_store_endpoint.DeviceIdentity(ip, None)),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.install_log_capture()

    def tearDown(self):
        super().tearDown()
        self.token_dir.cleanup()

    def install_log_capture(self):
        lines = self.log_lines

        class ListHandler(logging.Handler):
            def emit(self, record):
                lines.append(self.format(record))

        handler = ListHandler()
        root_logger = logging.getLogger()
        previous_level = root_logger.level
        root_logger.addHandler(handler)
        root_logger.setLevel(logging.DEBUG)
        self.addCleanup(root_logger.removeHandler, handler)
        self.addCleanup(root_logger.setLevel, previous_level)

    def fake_write(self, name, value, note):
        self.writes.append((name, value, note))
        return self.write_result

    def post(self, path, payload=None, raw_body=None, headers=None):
        body = raw_body if raw_body is not None else json.dumps(payload).encode("utf-8")
        merged = {"Content-Type": "application/json", "Origin": "http://127.0.0.1:%d" % self.fx.port}
        if headers:
            merged.update(headers)
        return self.fx.request("POST", path, body=body, extra_headers=merged)

    def store_value(self, token, value=DUMMY_VALUE, note=DUMMY_NOTE, **kwargs):
        return self.post("/api/secret/store", {"token": token, "value": value, "note": note}, **kwargs)

    def unknown_route_body(self):
        return self.fx.request("GET", "/api/does-not-exist")[2]


class _FakeHeaders:
    """Minimal stand-in for http.client.HTTPMessage's get_all (case-insensitive names)."""

    def __init__(self, pairs):
        self.pairs = pairs

    def get_all(self, name, failobj=None):
        found = [value for key, value in self.pairs if key.lower() == name.lower()]
        return found or failobj


class FormPageTest(SecretEndpointTestBase):
    def test_form_page_headers(self):
        status, headers, body = self.fx.request("GET", "/secret")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        csp = headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertIn(b"/static/secret/form.js", body)

    def test_form_page_isolates_its_opener(self):
        _status, headers, _body = self.fx.request("GET", "/secret")
        self.assertEqual(headers["Cross-Origin-Opener-Policy"], "same-origin")

    def test_form_page_has_no_inline_script_or_style_or_third_party(self):
        _status, _headers, body = self.fx.request("GET", "/secret")
        text = body.decode("utf-8")
        self.assertNotIn("<script>", text)
        self.assertNotIn("style=", text)
        self.assertNotIn("<style", text)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        self.assertIn('autocomplete="off"', text)
        self.assertRegex(text, r'<button id="continue"[^>]*>')
        self.assertRegex(text, r'<input id="value"[^>]*type="password"')

    def test_get_never_touches_tokens(self):
        token = self.store.mint("passport-number", False)
        for path in ("/secret", "/secret/", "/secret?x=" + token):
            self.assertEqual(self.fx.request("GET", path)[0], 200)
        self.assertIsNotNone(self.store.check(token).pending)

    def test_get_on_api_routes_is_404(self):
        self.assertEqual(self.fx.request("GET", "/api/secret/check")[0], 404)
        self.assertEqual(self.fx.request("GET", "/api/secret/store")[0], 404)


class CheckRouteTest(SecretEndpointTestBase):
    def test_check_reports_grant_and_does_not_consume(self):
        token = self.store.mint("passport-number", True)
        for _ in range(3):
            status, headers, body = self.post("/api/secret/check", {"token": token})
            self.assertEqual(status, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(json.loads(body), {"name": "passport-number", "replaces_existing": True, "expires_in_seconds": TOKEN_TTL_SECONDS})
        self.assertEqual(self.store_value(token)[0], 200)

    def test_bad_tokens_look_like_unknown_routes(self):
        self.store.mint("passport-number", False)
        for payload in ({"token": "x" * 43}, {"token": None}, {}, [1, 2], "string"):
            status, _headers, body = self.post("/api/secret/check", payload)
            self.assertEqual(status, 404)
            self.assertEqual(body, self.unknown_route_body())
        status, _headers, _body = self.post("/api/secret/check", raw_body=b"\xff\xfe not json")
        self.assertEqual(status, 404)


class StoreRouteTest(SecretEndpointTestBase):
    def test_happy_path_writes_burns_and_notifies(self):
        token = self.store.mint("passport-number", False)
        status, headers, body = self.store_value(token)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"stored": "passport-number"})
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(self.writes, [("passport-number", DUMMY_VALUE, DUMMY_NOTE)])
        self.assertEqual(self.notices, [["stored", "passport-number"]])
        self.assertIsNone(self.store.check(token).pending)

    def test_replay_is_404(self):
        token = self.store.mint("passport-number", False)
        self.assertEqual(self.store_value(token)[0], 200)
        status, _headers, body = self.store_value(token, value="second-value")
        self.assertEqual(status, 404)
        self.assertEqual(body, self.unknown_route_body())
        self.assertEqual(len(self.writes), 1)

    def test_expired_is_404(self):
        token = self.store.mint("passport-number", False)
        self.clock.now += TOKEN_TTL_SECONDS
        self.assertEqual(self.store_value(token)[0], 404)
        self.assertEqual(self.writes, [])

    def test_wrong_token_is_404_and_writes_nothing(self):
        self.store.mint("passport-number", False)
        self.assertEqual(self.store_value("A" * 43)[0], 404)
        self.assertEqual(self.writes, [])

    def test_missing_origin_is_403(self):
        token = self.store.mint("passport-number", False)
        body = json.dumps({"token": token, "value": DUMMY_VALUE}).encode()
        status, _headers, _body = self.fx.request("POST", "/api/secret/store", body=body, extra_headers={"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        status, _headers, _body = self.fx.request("POST", "/api/secret/check", body=body, extra_headers={"Content-Type": "application/json"})
        self.assertEqual(status, 403)
        self.assertEqual(self.writes, [])
        self.assertIsNotNone(self.store.check(token).pending)

    def test_foreign_or_null_origin_is_403(self):
        token = self.store.mint("passport-number", False)
        for origin in ("https://evil.example", "null", "http://127.0.0.1:1"):
            self.assertEqual(self.store_value(token, headers={"Origin": origin})[0], 403)
        self.assertEqual(self.writes, [])

    def test_form_encoded_csrf_is_415(self):
        token = self.store.mint("passport-number", False)
        for content_type in ("application/x-www-form-urlencoded", "text/plain", "multipart/form-data"):
            self.assertEqual(self.store_value(token, headers={"Content-Type": content_type})[0], 415)
        self.assertEqual(self.writes, [])

    def test_options_preflight_is_405(self):
        self.assertEqual(self.fx.request("OPTIONS", "/api/secret/store")[0], 405)

    def test_oversized_body_is_413(self):
        token = self.store.mint("passport-number", False)
        status, _headers, _body = self.store_value(token, value="x" * 3000)
        self.assertEqual(status, 413)
        self.assertIsNotNone(self.store.check(token).pending)

    def test_invalid_values_are_400_and_token_survives(self):
        token = self.store.mint("passport-number", False)
        for value in ("", None, 123, "tab\there", "two\nlines", "ünïcode", "x" * 257):
            status, _headers, body = self.store_value(token, value=value)
            self.assertEqual(status, 400, repr(value))
            self.assertNotIn(b"x" * 20, body)
        self.assertEqual(self.store_value(token, note="n" * 201)[0], 400)
        self.assertEqual(self.store_value(token, note=["list"])[0], 400)
        self.assertEqual(self.writes, [])
        self.assertEqual(self.store_value(token)[0], 200)

    def test_only_one_trailing_newline_is_stripped(self):
        token = self.store.mint("passport-number", False)
        self.assertEqual(self.store_value(token, value=" padded value \n", note="")[0], 200)
        self.assertEqual(self.writes, [("passport-number", " padded value ", "")])
        token = self.store.mint("passport-number", False)
        self.assertEqual(self.store_value(token, value="value\n\n")[0], 400)

    def test_missing_note_defaults_to_empty(self):
        token = self.store.mint("passport-number", False)
        status, _headers, _body = self.post("/api/secret/store", {"token": token, "value": DUMMY_VALUE})
        self.assertEqual(status, 200)
        self.assertEqual(self.writes, [("passport-number", DUMMY_VALUE, "")])

    def test_write_failure_is_500_and_token_survives(self):
        token = self.store.mint("passport-number", False)
        self.write_result = False
        status, _headers, body = self.store_value(token)
        self.assertEqual(status, 500)
        self.assertNotIn(DUMMY_VALUE.encode(), body)
        self.assertEqual(self.notices, [])
        self.write_result = True
        self.assertEqual(self.store_value(token)[0], 200)

    def test_writer_exception_is_500_without_value_in_logs(self):
        token = self.store.mint("passport-number", False)

        def exploding_write(name, value, note):
            raise RuntimeError("boom with " + value)

        with mock.patch.object(secret_store_endpoint.secret_keychain_writer, "write_secret_to_keychain", exploding_write):
            status, _headers, body = self.store_value(token)
        self.assertEqual(status, 500)
        self.assertNotIn(DUMMY_VALUE.encode(), body)
        self.assertTrue(any("RuntimeError" in line for line in self.log_lines))
        for line in self.log_lines:
            self.assertNotIn(DUMMY_VALUE, line)

    def test_value_and_token_never_logged_or_echoed(self):
        token = self.store.mint("passport-number", False)
        responses = [
            self.post("/api/secret/check", {"token": token}),
            self.store_value(token, value=DUMMY_VALUE + "\u00e9"),
            self.store_value(token),
            self.store_value(token),
        ]
        for _status, headers, body in responses:
            self.assertNotIn(DUMMY_VALUE.encode(), body)
            self.assertNotIn(token.encode(), body)
            self.assertNotIn(DUMMY_VALUE, json.dumps(headers))
        self.assertTrue(self.log_lines, "expected access-log lines")
        for line in self.log_lines:
            self.assertNotIn(DUMMY_VALUE, line)
            self.assertNotIn(DUMMY_NOTE, line)
            self.assertNotIn(token, line)

    def test_both_addresses_of_one_device_share_a_block_and_alert_names_it(self):
        token = self.store.mint("passport-number", False)
        directory = {"100.64.0.11": "100.64.0.11", "fd7a:115c:a1e0::11": "100.64.0.11"}
        resolver = lambda ip: secret_store_endpoint.DeviceIdentity(directory.get(ip, ip) if ip else None, "phone-host" if ip in directory else None)
        with mock.patch.object(secret_store_endpoint, "resolve_device", resolver):
            for index in range(BAD_TOKEN_LIMIT):
                address = "100.64.0.11" if index % 2 else "fd7a:115c:a1e0::11"
                self.post("/api/secret/check", {"token": "z" * 43}, headers={"X-Forwarded-For": address})
            self.assertEqual(self.notices[-1][0:2], ["blocked", "100.64.0.11"])
            self.assertEqual(self.notices[-1][3:], ["device", "phone-host"])
            self.assertEqual(self.store_value(token, headers={"X-Forwarded-For": "fd7a:115c:a1e0::11"})[0], 404)
            self.assertEqual(self.store_value(token, headers={"X-Forwarded-For": "100.64.0.22"})[0], 200)

    def test_block_on_raw_address_holds_after_the_device_lookup_recovers(self):
        token = self.store.mint("passport-number", False)
        raw = "fd7a:115c:a1e0::30"
        for _ in range(BAD_TOKEN_LIMIT):
            self.post("/api/secret/check", {"token": "z" * 43}, headers={"X-Forwarded-For": raw})
        node = ("100.64.0.30", raw)
        mapped = lambda ip: secret_store_endpoint.DeviceIdentity("100.64.0.30" if ip in node else ip, None, node if ip in node else ())
        with mock.patch.object(secret_store_endpoint, "resolve_device", mapped):
            self.assertEqual(self.store_value(token, headers={"X-Forwarded-For": raw})[0], 404)
            self.assertEqual(self.store_value(token, headers={"X-Forwarded-For": "100.64.0.30"})[0], 404, "the node's other address too")
        self.assertEqual(self.writes, [])

    def test_unreadable_state_alerts_with_its_own_cause(self):
        self.store.mint("passport-number", False)
        (self.store.state_dir / "pending-tokens.json").write_text("{corrupt")
        self.assertEqual(self.post("/api/secret/check", {"token": "z" * 43})[0], 404)
        self.assertEqual(self.notices[-1][0:2], ["blocked", "everyone"])
        self.assertEqual(self.notices[-1][3], "state-unreadable")

    def test_device_block_scoped_by_forwarded_for(self):
        token = self.store.mint("passport-number", False)
        attacker = {"X-Forwarded-For": "100.64.0.11"}
        for _ in range(BAD_TOKEN_LIMIT):
            self.post("/api/secret/check", {"token": "z" * 43}, headers=attacker)
        self.assertEqual(len(self.notices), 1)
        self.assertEqual(self.notices[0][:2], ["blocked", "100.64.0.11"])
        self.assertEqual(int(self.notices[0][2]), int(self.clock.now + BLOCK_SECONDS))
        status, headers, body = self.store_value(token, headers=attacker)
        self.assertEqual(status, 404)
        self.assertEqual(body, self.unknown_route_body())
        self.assertEqual(self.writes, [])
        self.assertEqual(self.store_value(token, headers={"X-Forwarded-For": "100.64.0.22"})[0], 200, "the operator's phone keeps working")

    def test_missing_or_forged_forwarded_for_counts_as_unknown_and_blocks_globally(self):
        token = self.store.mint("passport-number", False)
        spoofs = [
            {},
            {"X-Forwarded-For": "not-an-ip"},
            {"X-Forwarded-For": "100.64.0.11, 100.64.0.12"},
        ]
        for index in range(BAD_TOKEN_LIMIT):
            self.post("/api/secret/check", {"token": "z" * 43}, headers=spoofs[index % len(spoofs)])
        self.assertEqual(self.notices[-1][:2], ["blocked", "everyone"])
        self.assertEqual(self.notices[-1][3], "unknown")
        self.assertEqual(self.store_value(token, headers={"X-Forwarded-For": "100.64.0.22"})[0], 404)
        self.assertEqual(self.writes, [])

    def test_duplicate_forwarded_for_headers_are_unknown(self):
        handler_class = server_module.MineruRequestHandler
        self.assertIsNone(handler_class.client_source_from_headers(_FakeHeaders([("X-Forwarded-For", "100.64.0.1"), ("X-Forwarded-For", "100.64.0.2")])))
        self.assertIsNone(handler_class.client_source_from_headers(_FakeHeaders([("X_Forwarded_For", "100.64.0.1")])))
        self.assertIsNone(handler_class.client_source_from_headers(_FakeHeaders([])))
        self.assertEqual(handler_class.client_source_from_headers(_FakeHeaders([("x-forwarded-for", " 100.64.0.1 ")])), "100.64.0.1")
        self.assertEqual(handler_class.client_source_from_headers(_FakeHeaders([("X-Forwarded-For", "fd7a:115c:a1e0::1")])), "fd7a:115c:a1e0::1")

    def test_block_log_line_once_per_block_and_no_secrets(self):
        token = self.store.mint("passport-number", False)
        for _ in range(BAD_TOKEN_LIMIT * 3):
            self.post("/api/secret/check", {"token": "z" * 43}, headers={"X-Forwarded-For": "100.64.0.11"})
        self.assertEqual(sum("blocked" in line and "secret store" in line for line in self.log_lines), 1)
        for line in self.log_lines:
            self.assertNotIn(token, line)

    def test_form_html_is_not_reachable_under_static(self):
        status, _headers, body = self.fx.request("GET", "/static/secret/form.html")
        self.assertEqual(status, 404)

    def test_double_submit_replay_does_not_count_toward_lockout(self):
        token = self.store.mint("passport-number", False)
        self.assertEqual(self.store_value(token)[0], 200)
        for _ in range(BAD_TOKEN_LIMIT * 2):
            self.assertEqual(self.store_value(token)[0], 404)
        self.assertEqual(self.notices, [["stored", "passport-number"]])
        self.assertEqual(self.store_value(self.store.mint("other-name", False))[0], 200)

    def test_dead_token_404_is_identical_to_unknown_route_404(self):
        self.store.mint("passport-number", False)
        _s1, dead_headers, dead_body = self.post("/api/secret/check", {"token": "q" * 43})
        _s2, unknown_headers, unknown_body = self.post("/api/nope", {"token": "q" * 43})
        self.assertEqual(dead_body, unknown_body)
        dead_headers.pop("Date", None)
        unknown_headers.pop("Date", None)
        self.assertEqual(dead_headers, unknown_headers)

    def test_junk_content_length_is_400_without_traceback(self):
        status, _headers, _body = self.fx.request("POST", "/api/secret/store", body=b"{}", extra_headers={
            "Content-Type": "application/json", "Origin": "http://127.0.0.1:%d" % self.fx.port, "Content-Length": "CANARY-LEN-77"})
        self.assertEqual(status, 400)
        for line in self.log_lines:
            self.assertNotIn("CANARY-LEN-77", line)
            self.assertNotIn("Traceback", line)

    def test_note_with_backslash_is_400(self):
        token = self.store.mint("passport-number", False)
        self.assertEqual(self.store_value(token, note="drawer\\2")[0], 400)
        self.assertEqual(self.writes, [])


class SpawnNotifierTest(unittest.TestCase):
    def test_unspawnable_arguments_never_raise(self):
        secret_store_endpoint.spawn_notifier(["blocked", "everyone", "1", "device", "bad\x00name"])


class GateOnTest(SecretEndpointTestBase):
    def test_routes_stay_behind_the_gate_when_it_is_on(self):
        token = self.store.mint("passport-number", False)
        with mock.patch.object(server_module.unlock_gate, "is_gate_enabled", lambda: True), \
                mock.patch.object(server_module.unlock_gate, "request_has_valid_unlock_cookie", lambda headers: False):
            self.assertEqual(self.post("/api/secret/check", {"token": token})[0], 401)
            self.assertEqual(self.store_value(token)[0], 401)
            status, _headers, body = self.fx.request("GET", "/secret", extra_headers={"Accept": "text/html"})
            self.assertNotIn(b"/static/secret/form.js", body)
        self.assertEqual(self.writes, [])
        self.assertIsNotNone(self.store.check(token).pending)


if __name__ == "__main__":
    unittest.main()
