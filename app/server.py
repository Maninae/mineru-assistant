"""HTTP dispatcher + entry point for the Mineru web app.

The route table is declared once here; each handler lives in handlers.py.
Path allowlist enforcement, extension checks, and JSON body caps live in
http_helpers.py so nothing gets re-implemented.

Binds 127.0.0.1:5195 by default (see config.HOST / config.PORT). Tailnet
exposure happens outside this process via `tailscale serve`; the server
never binds a wider interface.

Two boundary checks live here (not in per-route handlers), because they gate
every request equally:
  - Host-header allowlist: rejects DNS-rebinding attempts that trick a
    browser into POSTing to 127.0.0.1 with an attacker-controlled hostname.
  - Cross-origin write protection: POSTs must carry `Content-Type: application/json`
    (blocks the text/plain CSRF that skips preflight) and, when Origin is
    present, must originate from an allowed origin. OPTIONS returns 405 so
    no CORS preflight ever succeeds.

Python 3.9-compatible (system /usr/bin/python3). Stdlib only.
"""

import http
import http.server
import ipaddress
import logging
import re
import select
import socket
import sys
import urllib.parse
from typing import Callable, Dict, List, Optional, Set, Tuple

from config import (
    CHAT_DIR,
    CHAT_PUSH_TITLE,
    HOST,
    PORT,
    READ_ALLOWLIST,
    SERVE_HOSTNAMES,
    TAILNET_HOSTNAME,
    build_allowed_hosts,
    build_allowed_origins,
)
import brief_answer_endpoint
import bounded_http_server
from bounded_http_server import ThreadingHttpServer  # noqa: F401  (re-exported: tests and main use server.ThreadingHttpServer)
import chat_endpoints
import chat_history_endpoint
import chat_media_endpoint
import chat_media_retention
import chat_presence
import chat_push_notifier
import chat_stream
import chat_upload_endpoint
import handlers
import push_endpoints
import push_subscriptions
import request_body_reader
import request_log_guard
import shell_manifest
from request_log_guard import describe_crash, escape_for_log, log_for_request, loggable  # noqa: F401  (re-exported)
import secret_store_endpoint
import seen_ledger
import unlock_gate
import webapp_gate_mode
from http_helpers import MAX_JSON_BODY_BYTES, StreamingResponse, apply_security_headers, error_response


logger = logging.getLogger("mineru_app")


# --- Route table --------------------------------------------------------------

# (method, compiled_pattern, handler, wants_body)
ROUTES: List[Tuple[str, re.Pattern, Callable, bool]] = [
    ("GET", re.compile(r"^/$"), handlers.handle_root, False),
    ("GET", re.compile(r"^/lock/?$"), handlers.handle_lock_screen, False),
    ("GET", re.compile(r"^/manifest\.webmanifest$"), handlers.handle_manifest, False),
    ("GET", re.compile(r"^/sw\.js$"), handlers.handle_service_worker, False),
    ("GET", re.compile(r"^/static/(?P<rel>.+)$"), handlers.handle_static, False),
    ("GET", re.compile(r"^/api/feeds/?$"), handlers.handle_feeds_index, False),
    ("GET", re.compile(r"^/api/feed/(?P<feed_id>[A-Za-z0-9_-]+)/?$"), handlers.handle_feed_page, False),
    ("GET", re.compile(r"^/api/brief/(?P<feed_id>[A-Za-z0-9_-]+)/(?P<filename>.+)$"), handlers.handle_brief_detail, False),
    ("GET", re.compile(r"^/api/library/(?P<source>[A-Za-z0-9_-]+)(?:/(?P<relpath>.+))?/?$"), handlers.handle_library, False),
    ("GET", re.compile(r"^/raw/library/(?P<source>[A-Za-z0-9_-]+)/(?P<relpath>.+)$"), handlers.handle_raw_library, False),
    ("GET", re.compile(r"^/sandbox/library/(?P<source>[A-Za-z0-9_-]+)/(?P<relpath>.+)$"), handlers.handle_sandbox_library, False),
    ("GET", re.compile(r"^/api/pulse/?$"), handlers.handle_pulse, False),
    ("GET", re.compile(r"^/api/today/?$"), handlers.handle_today, False),
    ("GET", re.compile(r"^/api/search/?$"), handlers.handle_search, False),
    ("POST", re.compile(r"^/api/seen/?$"), handlers.handle_seen_post, True),
    ("POST", re.compile(r"^/api/brief/(?P<feed_id>[^/]+)/(?P<filename>[^/]+)/answer/?$"), brief_answer_endpoint.handle_brief_answer_post, True),
    # POST-only, so it never meets the GET library route; relpath is one %2F-encoded segment.
    ("POST", re.compile(r"^/api/library/(?P<source>[A-Za-z0-9_-]+)/(?P<relpath>[^/]+)/answer/?$"), brief_answer_endpoint.handle_library_answer_post, True),
    ("POST", re.compile(r"^/api/unlock/?$"), handlers.handle_unlock, True),
    ("GET", re.compile(r"^/api/push/vapid-key/?$"), push_endpoints.handle_push_vapid_key, False),
    ("POST", re.compile(r"^/api/push/subscribe/?$"), push_endpoints.handle_push_subscribe, True),
    ("POST", re.compile(r"^/api/push/unsubscribe/?$"), push_endpoints.handle_push_unsubscribe, True),
    # The /secret store flow (secret_store_endpoint.py): token-gated, Origin required, never cached.
    ("GET", re.compile(r"^/secret/?$"), secret_store_endpoint.handle_secret_form_page, False),
    ("POST", re.compile(r"^/api/secret/check/?$"), secret_store_endpoint.handle_secret_check_post, True),
    ("POST", re.compile(r"^/api/secret/store/?$"), secret_store_endpoint.handle_secret_store_post, True),
    # Web chat (contract #19): `requires_chat` routes 404 unless `unlock_gate.chat_allowed()`.
    ("POST", re.compile(r"^/api/chat/send/?$"), chat_endpoints.handle_chat_send, True),
    ("POST", re.compile(r"^/api/chat/pause/?$"), chat_endpoints.handle_chat_pause, True),
    ("POST", re.compile(r"^/api/chat/unlock/?$"), chat_endpoints.handle_chat_unlock, True),
    ("POST", re.compile(r"^/api/chat/presence/?$"), chat_endpoints.handle_chat_presence, True),
    ("GET", re.compile(r"^/api/chat/events/?$"), chat_endpoints.handle_chat_events, False),
    ("GET", re.compile(r"^/api/chat/history/?$"), chat_history_endpoint.handle_chat_history, False),
    ("GET", re.compile(r"^/api/chat/stream/?$"), chat_stream.handle_chat_stream, False),
    # Phase 3 media: the streamed upload (`streams_body`) and the read route (GET and HEAD, single Range).
    ("POST", re.compile(r"^/api/chat/upload/?$"), chat_upload_endpoint.handle_chat_upload, False),
    ("GET", re.compile(r"^/api/chat/media/(?P<media_id>[^/]+)/?$"), chat_media_endpoint.handle_chat_media, False),
]

# Every response under this prefix (guards, 401s and 404s included) is `no-store`.
NO_STORE_PATH_PREFIX = "/api/chat/"

# `X-App-Gate: off|on` on the shell and every chat response tells the client whether it may keep
# chat on the device (contract #22); `X-App-Build` on every response lets it spot a stale shell (#21).
APP_GATE_HEADER = "X-App-Gate"
APP_BUILD_HEADER = "X-App-Build"


def app_identity_headers(raw_path: str) -> Dict[str, str]:
    """The build id on every response, plus the gate mode on `/` and under `/api/chat/`."""
    headers = {APP_BUILD_HEADER: shell_manifest.current_build_id()}
    split = split_request_target(raw_path)
    path = split.path if split is not None else ""
    if path == "/" or path.startswith(NO_STORE_PATH_PREFIX):
        headers[APP_GATE_HEADER] = "on" if unlock_gate.is_gate_enabled() else "off"
    return headers


def drop_blank_query_values(strict_query: Dict[str, List[str]]) -> Dict[str, List[str]]:
    """`parse_qs(raw)` derived from `parse_qs(raw, keep_blank_values=True)` (blank values dropped)."""
    view: Dict[str, List[str]] = {}
    for name, values in strict_query.items():
        kept = [value for value in values if value]
        if kept:
            view[name] = kept
    return view


# --- Passphrase-gate exemption allowlist -------------------------------------
#
# When the gate is enabled (Keychain has the hash), every request outside this
# tiny set requires a valid `mineru_unlock` cookie. The set is intentionally
# path-literal — not a prefix match — so an attacker can't sneak a longer path
# (`/lock/../api/feeds`) or a `?query`-shaped extension past the check.
#
# Only the lock screen's OWN assets get in:
#   - POST /api/unlock: the unlock endpoint itself (must run write-guards too).
#   - GET  /lock:       the lock screen HTML.
#   - GET  /static/css/lock.css, /static/js/lock.js: its own tiny CSS + JS.
#   - GET  /static/css/tokens.css: shared theme tokens the lock screen reuses.
#   - GET  /static/icons/favicon.svg + apple-touch-icon-180.png: browser tab / iOS
#     home-screen icon so a locked tab still shows the Mineru mark.
#
# Notably NOT exempt (deliberately): /manifest.webmanifest, /sw.js, and the
# app's own bundle JS/CSS. A locked device must never load anything that could
# render app data or install a service worker over the app path.

EXEMPT_WHEN_LOCKED_POST_PATHS: Set[str] = {
    "/api/unlock",
    "/api/unlock/",
}

EXEMPT_WHEN_LOCKED_GET_PATHS: Set[str] = {
    "/lock",
    "/lock/",
    "/static/css/lock.css",
    "/static/css/tokens.css",
    "/static/js/lock.js",
    "/static/icons/favicon.svg",
    "/static/icons/apple-touch-icon-180.png",
}


def is_request_exempt_when_locked(method: str, path: str) -> bool:
    """True iff the (method, path) pair is one of the lock-screen assets."""
    if method == "POST":
        return path in EXEMPT_WHEN_LOCKED_POST_PATHS
    if method in ("GET", "HEAD"):
        return path in EXEMPT_WHEN_LOCKED_GET_PATHS
    return False


def request_accepts_html(headers) -> bool:
    """Very small "is this a browser navigation" heuristic.

    The Accept header on a navigational load includes `text/html`; API/fetch
    calls request `application/json` (or `*/*` from curl). We use this only to
    pick between "serve the lock screen (browser)" and "return 401 (API)"
    when a gated request comes in without a valid cookie.
    """
    accept = (headers.get("Accept") or "").lower()
    return "text/html" in accept


JSON_CONTENT_TYPE = "application/json"
# Every method the dispatcher serves (HEAD runs as GET); anything else is 405 after the Host check.
DISPATCHED_METHODS = frozenset({"GET", "POST"})
# Socket timeout for reading the request line, headers and body (slowloris defense).
# The SSE stream replaces it with chat_stream.STREAM_WRITE_TIMEOUT_SECONDS after its headers.
REQUEST_READ_TIMEOUT_SECONDS = 15
def split_request_target(target: str) -> Optional[urllib.parse.SplitResult]:
    """`urlsplit(target)`, or None for a target it refuses (a bad IPv6 literal raises ValueError)."""
    try:
        return urllib.parse.urlsplit(target)
    except ValueError:
        return None


# Query strings the access line must not carry (an upload's `name` is the owner's file name).
REDACTED_QUERY_PATH_PREFIXES = ("/api/chat/upload",)


def redact_request_line(request_line: str) -> str:
    """The request line with the query of a REDACTED_QUERY_PATH_PREFIXES path cut to `?...`.

    The fallback for lines the dispatcher never routed; a routed request is logged from
    the path the router matched (`access_line_for_routed_request`).
    - Split exactly as the stdlib parser splits it (`str.split()`: any whitespace, so a
      double space, a tab or 0x1c cannot hide the target); every word with a
      query is checked, and the words are re-joined with single spaces.
    - Decided on `split_request_target(word).path`, the value the router matches, so an
      absolute-form target (`POST http://host/api/chat/upload?name=...`) and a
      percent-encoded spelling of the path are redacted too. A word urlsplit refuses loses
      its whole query.
    """
    words = request_line.split()
    for index, word in enumerate(words):
        if "?" not in word:
            continue
        split = split_request_target(word)
        if split is None:
            words[index] = word.partition("?")[0] + "?..."
        elif urllib.parse.unquote(split.path).startswith(REDACTED_QUERY_PATH_PREFIXES):
            words[index] = split.path + "?..."
    return " ".join(words)


def access_line_for_routed_request(command: str, routed: urllib.parse.SplitResult, version: str) -> str:
    """`METHOD path[?query] VERSION` rebuilt from what the router matched, query cut on a redacted path.

    The stdlib rewrites `//api/...` to `/api/...` before routing while the raw request line
    keeps the `//`, so re-parsing the raw line can miss a path the router served.
    """
    target = routed.path
    if routed.query:
        redacted = urllib.parse.unquote(routed.path).startswith(REDACTED_QUERY_PATH_PREFIXES)
        target += "?..." if redacted else "?" + routed.query
    return "%s %s %s" % (command, target, version)


def header_value_is_safe(value: object) -> bool:
    """False for any header name or value carrying CR or LF (response splitting)."""
    text = str(value)
    return "\r" not in text and "\n" not in text


# --- HTTP handler -------------------------------------------------------------

class MineruRequestHandler(http.server.BaseHTTPRequestHandler):
    """One-shot dispatcher over the ROUTES table.

    `allowed_hosts` and `allowed_origins` are populated in main() after the
    CLI port is resolved, so the same handler class works when the app is
    launched on a non-default port.
    """

    # Bland server identity — no framework or Python version disclosed.
    server_version = "Mineru"
    sys_version = ""
    # StreamRequestHandler applies this to the socket: an idle or trickling client is dropped.
    timeout = REQUEST_READ_TIMEOUT_SECONDS

    # Populated at startup with the port-parameterized allowlists.
    allowed_hosts: Set[str] = set()
    allowed_origins: Set[str] = set()

    def version_string(self) -> str:
        # Overriding version_string is what actually silences Python 3.9's
        # default `Server: BaseHTTP/0.6 Python/3.9.6` disclosure.
        return "Mineru"

    def log_message(self, format: str, *args) -> None:
        # Paths and counts only, per SECURITY: no brief bodies land in logs. Bounded per line
        # (request line cut to ~200 chars) and, for cookie-less requests, rate limited (contract #10a).
        log_for_request(logger, getattr(self, "request_is_owner", False), logging.INFO, "%s - %s",
                        self.client_address[0], loggable(format % args, 3 * 200))

    def log_request(self, code="-", size="-") -> None:
        """The access line, with the request line cut to ~200 characters (a 64 KB line must not reach the log)."""
        if isinstance(code, http.HTTPStatus):
            code = code.value
        routed = getattr(self, "routed_target", None)
        if routed is not None and self.command:
            line = access_line_for_routed_request(self.command, routed, self.request_version)
        else:
            line = redact_request_line(getattr(self, "requestline", ""))
        self.log_message('"%s" %s %s', loggable(line), str(code), str(size))

    def parse_request(self) -> bool:
        """The stdlib parser, minus HTTP/0.9: a two-word request line is a 400 (0.9 replies carry no headers).

        Checked on the raw line BEFORE the stdlib parses it: Python 3.9 would otherwise go
        on to wait for headers a 0.9 client never sends.
        """
        self.routed_target = None   # one handler serves every request on a keep-alive connection
        request_line = str(self.raw_requestline, "iso-8859-1").rstrip("\r\n")
        if len(request_line.split()) == 2:
            self.requestline = request_line
            self.command = None
            self.request_version = "HTTP/0.9"
            self.close_connection = True
            self.send_error(400)
            return False
        if not super().parse_request():
            return False
        if self.request_version == "HTTP/0.9":
            self.send_error(400)
            return False
        return True

    def tracked_connection(self):
        """This connection's admission record (bounded_http_server), or None outside that server."""
        tracker = getattr(self.server, "connection_tracker", None)
        return (tracker, tracker.record_for(self.request)) if tracker is not None else (None, None)

    def do_GET(self) -> None:
        self.dispatch("GET")

    # HEAD is treated as a GET whose body is dropped by BaseHTTPRequestHandler
    # (Python's http.server takes care of not writing the body for HEAD only
    # if `command` is set; we still just run the same handler and let write_
    # response emit headers-only when command is HEAD).
    def do_HEAD(self) -> None:
        self.dispatch("GET")

    def do_POST(self) -> None:
        self.dispatch("POST")

    def do_OPTIONS(self) -> None:
        """OPTIONS goes through the dispatcher's Host check, then 405 (no CORS preflight ever succeeds)."""
        self.dispatch("OPTIONS")

    def __getattr__(self, name: str):
        """Route every other `do_<METHOD>` through the dispatcher (Host check, then 405).

        BaseHTTPRequestHandler looks methods up with hasattr; without this an unknown
        method gets Python's own HTML 501 page, which skips the Host allowlist.
        """
        if name.startswith("do_"):
            return lambda: self.dispatch(name[3:])
        raise AttributeError(name)

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        """Framework-level errors (bad request line, URI too long, ...) as our JSON error with security headers.

        The status phrase is fixed text: the request line is never reflected.
        """
        self.close_connection = True
        # A malformed request line leaves the parser at HTTP/0.9, which writes the body with
        # no status line or headers (so no security headers): always answer as HTTP/1.0.
        if getattr(self, "request_version", "HTTP/0.9") == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
        try:
            phrase = http.HTTPStatus(code).phrase.lower()
        except ValueError:
            phrase = "error"
        status, headers_out, body = error_response(code, phrase)
        headers_out["Connection"] = "close"
        self.write_response(status, headers_out, body)

    def dispatch(self, method: str) -> None:
        # Headers are in: the connection's header deadline is met.
        tracker, connection_record = self.tracked_connection()
        if tracker is not None:
            tracker.set_deadline(connection_record, None)
        # Host allowlist — first line of defense against DNS rebinding. A
        # missing Host header is HTTP/1.1-illegal; reject with 400 like a
        # forged one.
        host_header = (self.headers.get("Host") or "").strip().lower()
        if host_header not in self.allowed_hosts:
            log_for_request(logger, False, logging.INFO, "host rejected: %s", loggable(host_header))
            status, headers_out, body = error_response(421, "misdirected request")
            self.write_response(status, headers_out, body)
            return

        framing_response = request_body_reader.framing_error(self.headers)
        if framing_response is not None:
            self.close_connection = True
            self.write_response(*framing_response)
            return

        if method not in DISPATCHED_METHODS:
            self.write_response(*error_response(405, "method not allowed"))
            return

        split = split_request_target(self.path)
        if split is None:   # e.g. `GET http://[x/`: urlsplit raises ValueError
            self.close_connection = True
            self.write_response(*error_response(400, "bad request target"))
            return
        self.routed_target = split   # the access line is built from this, not from the raw line

        # Passphrase gate. Runs BEFORE route matching so no data handler can
        # be reached before the cookie is validated. If the gate is disabled
        # (no Keychain hash, option A), this is a no-op and the app behaves
        # byte-identical to today. If the gate is enabled:
        #   - navigational GET without a valid cookie → serve the lock screen
        #   - anything else without a valid cookie → 401 {"error":"locked"}
        # The three-item exempt allowlist (unlock endpoint + lock screen +
        # its own static assets) is the ONLY thing that ever reaches the
        # ROUTES table while locked. `POST /api/unlock` is exempt from the
        # gate but still runs the dispatcher's Content-Type / Origin write-
        # guards (wants_body=True), so a CSRF or wrong-origin POST is 415/403
        # before it can spend hash-compare compute.
        # Owner = a valid unlock cookie with the gate on; with it off by config, a tailnet user device
        # (`Tailscale-User-Login`) or a loopback Host (#10a). Owner connections are never evicted
        # from the connection table and skip the anonymous body-read cap. Hygiene, never authentication.
        if unlock_gate.is_gate_enabled():
            self.request_is_owner = unlock_gate.request_has_valid_unlock_cookie(self.headers)
        else:
            self.request_is_owner = (webapp_gate_mode.is_gate_off_by_config()
                                     and webapp_gate_mode.request_is_owner_without_gate(self.headers, host_header))
        if self.request_is_owner and tracker is not None:
            tracker.mark_owner(connection_record)
        # Gate off by config: the tailnet is the boundary, checked on every request (Funnel never gets in).
        if (webapp_gate_mode.is_gate_off_by_config()
                and not webapp_gate_mode.request_admitted_without_gate(self.headers, host_header, split.path)):
            log_for_request(logger, False, logging.INFO, "gate off: refused a request with no tailnet login (Funnel or tagged device?)")
            self.write_response(*error_response(404, "not found"))
            return
        if unlock_gate.is_gate_enabled():
            if not is_request_exempt_when_locked(method, split.path):
                if not self.request_is_owner:
                    if request_accepts_html(self.headers) and method in ("GET", "HEAD"):
                        status, headers_out, body = handlers.handle_lock_screen(None, None)
                    else:
                        status, headers_out, body = error_response(401, "locked")
                    self.write_response(status, headers_out, body)
                    return

        # One parse per request: strict handlers (`keep_blank_query_values`) see blank values
        # (`?limit=`); every other handler gets the usual view with blank pairs dropped.
        strict_query = urllib.parse.parse_qs(split.query, keep_blank_values=True)
        default_query = drop_blank_query_values(strict_query)
        for route_method, pattern, handler, wants_body in ROUTES:
            if route_method != method:
                continue
            match = pattern.match(split.path)
            if not match:
                continue
            # Chat runs only when allowed (gate on, or off by config); otherwise the route does not exist (same 404).
            if getattr(handler, "requires_chat", False) and not unlock_gate.chat_allowed():
                continue
            query = strict_query if getattr(handler, "keep_blank_query_values", False) else default_query
            try:
                if getattr(handler, "streams_body", False):
                    self.run_streamed_body_handler(handler, match, query, host_header)
                    return
                if wants_body:
                    guard_response = self.enforce_write_guards(getattr(handler, "requires_origin", False))
                    if guard_response is not None:
                        self.write_response(*guard_response)
                        return
                    # Framing was validated above (framing_error): one digits-only Content-Length.
                    length = request_body_reader.parse_content_length(self.headers)
                    # A handler may raise its own cap (answer notes); default 4 KiB.
                    max_body_bytes = getattr(handler, "max_body_bytes", MAX_JSON_BODY_BYTES)
                    if length < 0 or length > max_body_bytes:
                        status, headers_out, body = error_response(413, "body too large")
                    else:
                        raw_body = request_body_reader.read_request_body(self, length)
                        if raw_body is None:
                            return   # answered (503/400) or dropped: no handler runs, nothing counted
                        # `host` threads the (already Host-allowlist-validated) request
                        # Host into wants_body handlers. handle_unlock uses it to decide
                        # whether the Set-Cookie carries `Secure` (on for the HTTPS
                        # tailnet, off for plain-HTTP loopback dev/QA). Other body
                        # handlers accept and ignore it.
                        handler_kwargs = {"host": host_header}
                        if getattr(handler, "wants_client_source", False):
                            handler_kwargs["client_source"] = self.client_source_from_headers(self.headers)
                        status, headers_out, body = handler(match, query, raw_body, **handler_kwargs)
                elif getattr(handler, "wants_headers", False):
                    result = handler(match, query, headers=self.headers)
                    if isinstance(result, StreamingResponse):
                        self.write_streaming_response(result)
                        return
                    status, headers_out, body = result
                else:
                    status, headers_out, body = handler(match, query)
            except Exception as unexpected_error:
                logger.error("handler crashed on %s %s (%s)", method, loggable(split.path),
                             describe_crash(unexpected_error))
                status, headers_out, body = error_response(500, "internal error")
            self.write_response(status, headers_out, body)
            return
        status, headers_out, body = error_response(404, "not found")
        self.write_response(status, headers_out, body)

    def run_streamed_body_handler(self, handler, match, query, host_header: str) -> None:
        """Dispatch a `streams_body` handler (the chat upload) and write its response.

        Same write guards as a JSON POST, except the handler's own `required_content_type`
        must match exactly; `Content-Length` is required (411). The handler gets a
        `StreamedRequestBody` and copies the body itself; it returns None when the client
        vanished (no response). A refusal written before the body was read closes the
        connection after a bounded drain, so the client can still read it.
        """
        guard_response = self.enforce_write_guards(getattr(handler, "requires_origin", False),
                                                   getattr(handler, "required_content_type", JSON_CONTENT_TYPE))
        if guard_response is None and not self.headers.get_all("Content-Length"):
            guard_response = error_response(411, "content-length required")
        length = request_body_reader.parse_content_length(self.headers) or 0
        streamed_body = request_body_reader.StreamedRequestBody(self, length)
        crashed = False
        if guard_response is not None:
            result = guard_response
        else:
            try:
                result = handler(match, query, body=streamed_body, host=host_header)
            except Exception as unexpected_error:
                logger.error("handler crashed on POST %s (%s)", loggable(handler.__name__),
                             describe_crash(unexpected_error))
                crashed = True
                result = error_response(500, "internal error")
            if result is None:
                self.close_connection = True
                return
        # A refusal before the body was read, or a crash, must never leave body bytes to be parsed
        # as the next request: close (after a bounded drain, so the client can read the answer).
        if crashed or not streamed_body.fully_read:
            self.close_connection = True
        self.write_response(*result)
        if not streamed_body.fully_read:
            streamed_body.drain_after_response()

    def client_has_disconnected(self) -> bool:
        """True once the peer closed its side (readable socket that peeks zero bytes). Never blocks."""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    @staticmethod
    def client_source_from_headers(headers) -> Optional[str]:
        """The requesting device's tailnet IP, or None when it cannot be trusted.

        `tailscale serve` SETS `X-Forwarded-For` to the TCP peer's tailnet address and drops any inbound
        copy (verified on 1.106: forged lines arrive replaced, not appended), so through serve this is
        exactly one IP a tailnet client cannot forge. Several headers, a list, or a non-IP mean the request
        did not come through serve unaltered: None (the /secret block treats it as unknown, i.e. global).
        A local process hitting the loopback port directly can still forge it; see secret_block_state.py.
        """
        values = headers.get_all("X-Forwarded-For") or []
        if len(values) != 1:
            return None
        try:
            return str(ipaddress.ip_address(values[0].strip()))
        except ValueError:
            return None

    def enforce_write_guards(self, requires_origin: bool = False,
                             required_content_type: str = JSON_CONTENT_TYPE) -> Optional[Tuple[int, Dict[str, str], bytes]]:
        """CSRF-hardening checks for state-changing requests.

        Returns an error triple to short-circuit dispatch, or None to proceed.

        - Require Content-Type: application/json. The text/plain CSRF variant
          that bypasses CORS preflight can't set this without triggering an
          OPTIONS preflight, which we 405.
        - If Origin is present, it must be in the allowlist. Same-origin
          browser POSTs always set Origin (fetch/XHR), so a present-but-wrong
          value is a cross-site attempt. A missing Origin is only produced by
          legitimate non-browser clients (curl, tests), and those are still
          blocked by the Content-Type check unless they set it explicitly.
        - A `streams_body` handler names its own `required_content_type` (the chat
          upload: exactly `application/octet-stream`, which a cross-site form cannot send).
        - A handler marked `requires_origin` (the /secret routes) also refuses a
          MISSING Origin, so only a same-origin browser page can reach it.
        """
        is_owner = getattr(self, "request_is_owner", False)
        raw_content_type = (self.headers.get("Content-Type") or "")
        content_type = raw_content_type.split(";", 1)[0].strip().lower()
        if required_content_type != JSON_CONTENT_TYPE:
            content_type = raw_content_type.strip().lower()   # a streamed upload's type: exact, no parameters
        if content_type != required_content_type:
            log_for_request(logger, is_owner, logging.INFO, "write rejected: content-type=%s",
                            loggable(raw_content_type))
            return error_response(415, "content-type must be %s" % required_content_type)

        origin = self.headers.get("Origin")
        if origin is None and requires_origin:
            log_for_request(logger, is_owner, logging.INFO, "write rejected: origin missing")
            return error_response(403, "origin not allowed")
        if origin is not None and origin not in self.allowed_origins:
            log_for_request(logger, is_owner, logging.INFO, "write rejected: origin=%s", loggable(origin))
            return error_response(403, "origin not allowed")
        return None

    def write_streaming_response(self, response: StreamingResponse) -> None:
        """Send headers (security headers re-imposed), then stream until the producer returns.

        The connection always closes afterwards; a disconnect or write timeout ends it
        quietly; `release` runs exactly once (HEAD included). A `deadline_seconds` response is
        handed to the connection reaper, which cuts the socket when it runs out.
        """
        tracker, connection_record = self.tracked_connection()
        try:
            self.close_connection = True
            if response.deadline_seconds is not None and tracker is not None:
                tracker.set_deadline(connection_record, response.deadline_seconds)
            stream_headers = apply_security_headers(dict(response.headers, **app_identity_headers(self.path)))
            if response.content_security_policy:
                stream_headers["Content-Security-Policy"] = response.content_security_policy
            if not all(header_value_is_safe(key) and header_value_is_safe(value) for key, value in stream_headers.items()):
                logger.error("stream response refused: header carried CR/LF (HeaderInjectionRefused)")
                self.write_response(*error_response(500, "internal error"))
                return
            self.send_response(response.status)
            for key, value in stream_headers.items():
                self.send_header(key, value)
            self.end_headers()
            if self.command == "HEAD":
                return
            self.connection.settimeout(chat_stream.STREAM_WRITE_TIMEOUT_SECONDS)

            def write_chunk(chunk: bytes) -> None:
                self.wfile.write(chunk)
                self.wfile.flush()

            response.produce(write_chunk, self.client_has_disconnected)
        except (BrokenPipeError, ConnectionResetError, socket.timeout, OSError):
            pass   # client went away or stalled past the write timeout
        finally:
            response.release()

    def write_response(self, status: int, headers_out: Dict[str, str], body: bytes) -> None:
        # Response splitting guard: a CR or LF in any header (e.g. a file name in
        # Content-Disposition) refuses the whole response.
        if not all(header_value_is_safe(key) and header_value_is_safe(value) for key, value in headers_out.items()):
            logger.error("response refused: header carried CR/LF (HeaderInjectionRefused)")
            status, headers_out, body = error_response(500, "internal error")
        split = split_request_target(getattr(self, "path", "") or "")
        if split is not None and split.path.startswith(NO_STORE_PATH_PREFIX):
            headers_out = dict(headers_out, **{"Cache-Control": "no-store"})
        headers_out = dict(headers_out, **app_identity_headers(getattr(self, "path", "") or ""))
        try:
            self.send_response(status)
            for key, value in headers_out.items():
                self.send_header(key, value)
            self.end_headers()
            # HEAD returns headers only; the Content-Length header is preserved so
            # clients still see the payload size that GET would have delivered.
            if body and self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            # Client hung up, or the reaper shut the socket at its deadline: nothing to answer.
            self.close_connection = True


# --- Entry point --------------------------------------------------------------

def parse_cli_port(argv: List[str]) -> int:
    """Optional `--port N` override for dev/testing."""
    port = PORT
    for i, arg in enumerate(argv):
        if arg == "--port" and i + 1 < len(argv):
            try:
                port = int(argv[i + 1])
            except ValueError:
                pass
    return port


def start_chat_services(chat_allowed: bool) -> bool:
    """Web chat's background work, only while chat is allowed (contract #19): idempotency seed, push, media retention.

    Returns whether anything was started.
    """
    if not chat_allowed:
        return False
    chat_endpoints.seed_idempotency_ledger()
    chat_push_notifier.start_chat_push_notifier(CHAT_DIR, chat_presence.PRESENCE, CHAT_PUSH_TITLE)
    chat_media_retention.start_media_retention(CHAT_DIR)
    return True


def main(argv: Optional[List[str]] = None) -> int:
    """Bind and serve forever."""
    argv = argv if argv is not None else sys.argv[1:]
    logging.basicConfig(
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        level=logging.INFO,
    )
    seen_ledger.ensure_state_dir()
    request_log_guard.tighten_stderr_log_mode()   # launchd creates the log 0644
    port = parse_cli_port(argv)

    # Probe the passphrase-gate state once at startup. This is the ONLY
    # Keychain access the app ever makes off the request path — the log
    # line either says "ENABLED" (option B) or "disabled (option A)" and
    # you can trust it for the rest of this process's lifetime.
    if webapp_gate_mode.is_gate_off_by_config():
        # Gate off assumes `tailscale serve` (tailnet only): a public name would publish an open AI session.
        public_names = webapp_gate_mode.non_tailnet_served_names(TAILNET_HOSTNAME, SERVE_HOSTNAMES)
        if public_names:
            logger.critical("passphrase-gate OFF refuses to start: %d served name(s) are not *.ts.net", len(public_names))
            return 2
    unlock_gate.probe_gate_at_startup()
    if start_chat_services(unlock_gate.chat_allowed()) and not unlock_gate.is_gate_enabled():
        logger.info("web chat ON without a passphrase; push subscriptions stored: %d",
                    len(push_subscriptions.load_subscriptions()))
    logger.info("app shell build %s (%d files)", shell_manifest.current_build_id(), shell_manifest.manifest_size())

    # Tailnet exposure is a security boundary: the served ts.net name must be in
    # the Host allowlist. Unset means loopback-only — legitimate for local dev,
    # but a misconfig if you meant to expose over the tailnet, so say so loudly.
    if not TAILNET_HOSTNAME:
        logger.warning(
            "MINERU_TAILNET_HOSTNAME is not set - serving loopback-only. To expose "
            "over the tailnet via `tailscale serve`, set it to this app's ts.net name."
        )

    # The Host and Origin allowlists depend on the CLI port. Set them on the
    # request handler class once so every thread sees the same values.
    MineruRequestHandler.allowed_hosts = build_allowed_hosts(port)
    MineruRequestHandler.allowed_origins = build_allowed_origins(port)

    server = ThreadingHttpServer((HOST, port), MineruRequestHandler)
    logger.info("Mineru web app listening on http://%s:%d/", HOST, port)
    logger.info("read allowlist: %d roots", len(READ_ALLOWLIST))
    for allowed_root in READ_ALLOWLIST:
        logger.info("  - %s", allowed_root)
    logger.info("allowed hosts: %s", sorted(MineruRequestHandler.allowed_hosts))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("shutdown requested")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
