"""The web app's threaded HTTP server: connection admission, request deadlines, quiet errors.

Threat: a peer that reaches the port without the unlock cookie must not be able to
lock the owner out by holding connections open (idle, trickling headers, or a
trickling body). Rules:
  - At most MAX_CONCURRENT_CONNECTIONS live connections. When full, a new
    connection EVICTS the oldest live connection that has not proved the unlock
    cookie and is still reading its headers or body (only when none is, the
    oldest one already in its handler, e.g. an in-flight unlock) (its socket is shut down, which wakes its blocked thread). A fresh
    owner connection sends its headers within milliseconds, so it is never the
    oldest; it is marked owner once the dispatcher validates its cookie and is
    then never evicted. Only when every live connection is the owner's does a new
    one get an immediate `503` (security headers included).
  - Whole-phase deadlines, not per-recv: request line + headers within
    HEADER_DEADLINE_SECONDS of accept, a request body within BODY_DEADLINE_SECONDS
    of starting to read it. `service_actions` (the serve loop's tick) reaps
    connections past their deadline.
  - The dispatcher admits at most MAX_ANONYMOUS_BODY_READS concurrent body reads
    from requests without a valid cookie (`anonymous_body_slots`), taken only after
    the body's first byte arrived (request_body_reader.py).
  - `handle_error`: one budgeted line per failure (request_log_guard), never a traceback.
  - Eviction and refusal warnings: at most one per COUNT_WARNING_INTERVAL_SECONDS.

Python 3.9, stdlib only.
"""

import http.server
import logging
import socket
import socketserver
import sys
import threading
import time
from typing import Callable, Dict, Optional

from http_helpers import error_response
import request_log_guard
from request_log_guard import describe_crash, log_for_request

logger = logging.getLogger(__name__)

# Comfortably above real use (a few devices, 8 chat streams) and far below the
# default 256 open-file limit of a launchd job.
MAX_CONCURRENT_CONNECTIONS = 64
MAX_ANONYMOUS_BODY_READS = 4
HEADER_DEADLINE_SECONDS = 3.0
BODY_DEADLINE_SECONDS = 5.0
# A cookie-less body waits this long for its first byte BEFORE taking an anonymous body slot.
BODY_FIRST_BYTE_SECONDS = 2.0
# How often the serve loop wakes to reap expired connections.
SERVE_POLL_INTERVAL_SECONDS = 0.25
REFUSAL_SEND_TIMEOUT_SECONDS = 1.0
REFUSAL_DRAIN_BYTES = 65536
NETWORK_ERROR_TYPES = (ConnectionError, socket.timeout, TimeoutError)
# Eviction / refusal warnings: at most one line per this many seconds, carrying the running count.
COUNT_WARNING_INTERVAL_SECONDS = 60.0


class IntervalCountWarning:
    """A counter that logs a warning on the first event and then at most once per interval."""

    def __init__(self, message: str, clock: Callable[[], float] = time.monotonic,
                 interval_seconds: float = COUNT_WARNING_INTERVAL_SECONDS) -> None:
        self.message = message   # formatted with (total, since the last line)
        self.clock = clock
        self.interval_seconds = interval_seconds
        self.count = 0
        self.reported_count = 0
        self.reported_at: Optional[float] = None
        self.lock = threading.Lock()

    def note(self) -> int:
        """Count one event; returns the running total."""
        with self.lock:
            self.count += 1
            now = self.clock()
            if self.reported_at is None or now - self.reported_at >= self.interval_seconds:
                logger.warning(self.message, self.count, self.count - self.reported_count)
                self.reported_at, self.reported_count = now, self.count
            return self.count


def build_refusal_bytes() -> bytes:
    """A complete `503` response (same JSON body and security headers as the dispatcher's errors)."""
    status, headers, body = error_response(503, "server busy")
    headers["Connection"] = "close"
    headers["Cache-Control"] = "no-store"
    head = "HTTP/1.0 %d Service Unavailable\r\n" % status
    head += "".join("%s: %s\r\n" % (key, value) for key, value in headers.items())
    return (head + "\r\n").encode("latin-1") + body


def shut_down_socket(sock) -> None:
    """Wake whatever thread is blocked on `sock`; never raises."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class TrackedConnection:
    """One accepted connection: when it opened, its current phase deadline, whether it is the owner's."""

    __slots__ = ("sock", "opened_at", "deadline", "is_owner", "evicted")

    def __init__(self, sock, opened_at: float, deadline: Optional[float]) -> None:
        self.sock = sock
        self.opened_at = opened_at
        self.deadline = deadline
        self.is_owner = False
        self.evicted = False


class ConnectionTracker:
    """Live connections, eviction of the oldest non-owner when full, deadline reaping."""

    def __init__(self, max_connections: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.max_connections = max_connections
        self.clock = clock
        self.records: Dict[int, TrackedConnection] = {}
        self.lock = threading.Lock()
        self.evicted_count = 0
        self.eviction_warning = IntervalCountWarning(
            "connection table: %d unauthenticated or expired connections dropped so far (%d since the last line)", clock)

    def live_records(self):
        return [record for record in self.records.values() if not record.evicted]

    def admit(self, sock) -> Optional[TrackedConnection]:
        """Track `sock` (evicting the oldest non-owner if full); None when only owner connections are live."""
        with self.lock:
            live = self.live_records()
            if len(live) >= self.max_connections:
                candidates = [record for record in live if not record.is_owner]
                if not candidates:
                    return None
                # Prefer connections still in the header or body phase (they have a deadline): a request
                # already in its handler (an in-flight unlock) is evicted only when nothing else is left.
                waiting = [record for record in candidates if record.deadline is not None]
                self.evict_locked(min(waiting or candidates, key=lambda record: record.opened_at))
            now = self.clock()
            record = TrackedConnection(sock, now, now + HEADER_DEADLINE_SECONDS)
            self.records[id(sock)] = record
            return record

    def evict_locked(self, record: TrackedConnection) -> None:
        record.evicted = True
        self.evicted_count = self.eviction_warning.note()
        shut_down_socket(record.sock)

    def record_for(self, sock) -> Optional[TrackedConnection]:
        with self.lock:
            return self.records.get(id(sock))

    def set_deadline(self, record: Optional[TrackedConnection], seconds_from_now: Optional[float]) -> None:
        """Start a phase deadline, or clear it with None."""
        if record is None:
            return
        with self.lock:
            record.deadline = None if seconds_from_now is None else self.clock() + seconds_from_now

    def mark_owner(self, record: Optional[TrackedConnection]) -> None:
        if record is None:
            return
        with self.lock:
            record.is_owner = True

    def release(self, sock) -> None:
        with self.lock:
            self.records.pop(id(sock), None)

    def reap_expired(self) -> int:
        """Shut down every live connection past its deadline; returns how many."""
        with self.lock:
            now = self.clock()
            expired = [record for record in self.live_records()
                       if record.deadline is not None and now > record.deadline]
            for record in expired:
                self.evict_locked(record)
            return len(expired)


class ThreadingHttpServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Threaded HTTP server with the admission and deadline rules in the module docstring."""

    daemon_threads = True
    allow_reuse_address = True
    max_concurrent_connections = MAX_CONCURRENT_CONNECTIONS
    max_anonymous_body_reads = MAX_ANONYMOUS_BODY_READS

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.connection_tracker = ConnectionTracker(self.max_concurrent_connections)
        self.anonymous_body_slots = threading.BoundedSemaphore(self.max_anonymous_body_reads)
        self.refused_connection_count = 0
        self.refusal_warning = IntervalCountWarning(
            "connection table full of owner connections; %d refused so far (%d since the last line)")

    def serve_forever(self, poll_interval: float = SERVE_POLL_INTERVAL_SECONDS) -> None:
        super().serve_forever(poll_interval)

    def service_actions(self) -> None:
        super().service_actions()
        self.connection_tracker.reap_expired()
        request_log_guard.LOG_ROTATOR.maybe_rotate()

    def process_request(self, request, client_address) -> None:
        if self.connection_tracker.admit(request) is None:
            self.refuse_connection(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connection_tracker.release(request)
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connection_tracker.release(request)

    def refuse_connection(self, request) -> None:
        """Answer 503 without reading the request, then close; never blocks the accept loop for long."""
        self.refused_connection_count = self.refusal_warning.note()
        try:
            request.settimeout(REFUSAL_SEND_TIMEOUT_SECONDS)
            request.sendall(build_refusal_bytes())
            request.shutdown(socket.SHUT_WR)
            request.setblocking(False)
            request.recv(REFUSAL_DRAIN_BYTES)   # unread request bytes would turn the close into a reset
        except OSError:
            pass
        self.shutdown_request(request)

    def handle_error(self, request, client_address) -> None:
        """One budgeted line per failure, never a traceback."""
        error = sys.exc_info()[1]
        peer = client_address[0] if client_address else "?"
        if isinstance(error, NETWORK_ERROR_TYPES):
            # Any peer can cause these at will: rate limited like other cookie-less lines.
            log_for_request(logger, False, logging.INFO, "connection from %s ended early (%s)", peer, type(error).__name__)
            return
        # Never a traceback: a peer can trigger these at will (e.g. a request target urlsplit refuses).
        log_for_request(logger, False, logging.ERROR, "request from %s failed outside the dispatcher (%s)",
                        peer, describe_crash(error))
