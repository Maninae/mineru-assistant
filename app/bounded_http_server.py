"""The web app's threaded HTTP server, with a cap on concurrent connections.

One thread per connection (a slow file read must not wedge the sidebar), but at
most MAX_CONCURRENT_CONNECTIONS at once: past that, a new connection gets an
immediate `503` (security headers included) and is closed, so a flood of idle
sockets cannot exhaust threads or file descriptors. Idle sockets that are
admitted are dropped by the handler's read timeout (`server.MineruRequestHandler.timeout`).

Python 3.9, stdlib only.
"""

import http.server
import logging
import socket
import socketserver
import threading

from http_helpers import error_response

logger = logging.getLogger(__name__)

# Comfortably above real use (a few devices, 8 chat streams) and far below the
# default 256 open-file limit of a launchd job.
MAX_CONCURRENT_CONNECTIONS = 64
REFUSAL_SEND_TIMEOUT_SECONDS = 1.0
REFUSAL_DRAIN_BYTES = 65536


def build_refusal_bytes() -> bytes:
    """A complete `503` response (same JSON body and security headers as the dispatcher's errors)."""
    status, headers, body = error_response(503, "server busy")
    headers["Connection"] = "close"
    headers["Cache-Control"] = "no-store"
    head = "HTTP/1.0 %d Service Unavailable\r\n" % status
    head += "".join("%s: %s\r\n" % (key, value) for key, value in headers.items())
    return (head + "\r\n").encode("latin-1") + body


class ThreadingHttpServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Threaded HTTP server that refuses connections past `max_concurrent_connections`."""

    daemon_threads = True
    allow_reuse_address = True
    max_concurrent_connections = MAX_CONCURRENT_CONNECTIONS

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.connection_slots = threading.BoundedSemaphore(self.max_concurrent_connections)
        self.refused_connection_count = 0

    def process_request(self, request, client_address) -> None:
        if not self.connection_slots.acquire(blocking=False):
            self.refuse_connection(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connection_slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connection_slots.release()

    def refuse_connection(self, request) -> None:
        """Answer 503 without reading the request, then close; never blocks the accept loop for long."""
        self.refused_connection_count += 1
        if self.refused_connection_count == 1 or self.refused_connection_count % 100 == 0:
            logger.warning("connection cap reached; %d connections refused so far", self.refused_connection_count)
        try:
            request.settimeout(REFUSAL_SEND_TIMEOUT_SECONDS)
            request.sendall(build_refusal_bytes())
            request.shutdown(socket.SHUT_WR)
            request.setblocking(False)
            request.recv(REFUSAL_DRAIN_BYTES)   # unread request bytes would turn the close into a reset
        except OSError:
            pass
        self.shutdown_request(request)
