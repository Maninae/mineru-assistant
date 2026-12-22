"""Request framing and body reads for the dispatcher (server.py), contract #10a.

- `framing_error(headers)`: strict framing for every request. Any
  `Transfer-Encoding` is refused (the app never reads chunked bodies, so a
  chunked body would be left unread); a `Content-Length` must appear at most
  once and be ASCII digits only (optional surrounding spaces/tabs). `1_0`,
  `+5`, `-1`, `0x10` and two headers are all 400.
- `read_request_body(handler, length)`: the declared body, or None when no
  handler may run (the response, if any, was already written):
    * A cookie-less body first waits up to BODY_FIRST_BYTE_SECONDS for its
      first byte WITHOUT holding one of the MAX_ANONYMOUS_BODY_READS slots, then
      takes what is already buffered; a body complete at that point never needs
      a slot. Only a body still incomplete takes one (the 5th concurrent one
      gets 503), so stalled sockets, silent or one byte in, cannot starve a
      complete unlock.
    * The whole body must arrive within BODY_DEADLINE_SECONDS of starting to
      wait (the server's reaper shuts the socket down at the deadline).
    * A body cut by the deadline or a vanished client never reaches a handler
      and logs one budgeted line, never a traceback. A client that closed
      early with a short body gets `400 incomplete body`.

Python 3.9, stdlib only.
"""

import logging
import re
from typing import Optional

import bounded_http_server
from http_helpers import error_response
from request_log_guard import log_for_request

logger = logging.getLogger("mineru_app")

# OWS around the digits is allowed (RFC 9110); 15 digits is far past any cap and keeps int() cheap.
CONTENT_LENGTH_PATTERN = re.compile(r"[ \t]*([0-9]{1,15})[ \t]*")


def parse_content_length(headers) -> Optional[int]:
    """The single, digits-only Content-Length (0 when absent); None when malformed or repeated."""
    values = headers.get_all("Content-Length") or []
    if not values:
        return 0
    if len(values) != 1:
        return None
    match = CONTENT_LENGTH_PATTERN.fullmatch(values[0])
    return int(match.group(1)) if match else None


def framing_error(headers):
    """An error triple for a request whose body framing the app refuses, else None."""
    if headers.get_all("Transfer-Encoding"):
        return error_response(400, "transfer-encoding not supported")
    if parse_content_length(headers) is None:
        return error_response(400, "bad content-length")
    return None


def wait_for_first_body_byte(handler) -> bool:
    """True once at least one body byte is readable (buffered or on the socket); False on timeout/EOF."""
    connection = handler.connection
    previous_timeout = connection.gettimeout()
    try:
        connection.settimeout(bounded_http_server.BODY_FIRST_BYTE_SECONDS)
        return bool(handler.rfile.peek(1))
    except OSError:
        return False
    finally:
        try:
            connection.settimeout(previous_timeout)
        except OSError:
            pass


def drop_connection(handler, reason: str) -> None:
    """No response, no handler: close quietly with one budgeted log line."""
    handler.close_connection = True
    log_for_request(logger, getattr(handler, "request_is_owner", False), logging.INFO,
                    "request body %s; connection dropped", reason)


def read_request_body(handler, length: int) -> Optional[bytes]:
    """The body of `length` bytes, or None when the request was answered or dropped (see module docstring)."""
    if not length:
        return b""
    is_owner = getattr(handler, "request_is_owner", False)
    tracker, connection_record = handler.tracked_connection()
    if tracker is not None:
        tracker.set_deadline(connection_record, bounded_http_server.BODY_DEADLINE_SECONDS)
    anonymous_slots = None
    first_chunk = b""
    try:
        if not is_owner:
            if not wait_for_first_body_byte(handler):
                drop_connection(handler, "never started")
                return None
            # Already buffered (peek filled it): no socket wait. A body that is complete here needs no slot.
            first_chunk = handler.rfile.read1(length)
            if len(first_chunk) == length:
                return first_chunk
            anonymous_slots = getattr(handler.server, "anonymous_body_slots", None)
            if anonymous_slots is not None and not anonymous_slots.acquire(blocking=False):
                anonymous_slots = None
                handler.close_connection = True
                status, headers_out, body = error_response(503, "server busy")
                headers_out["Retry-After"] = "1"
                handler.write_response(status, headers_out, body)
                return None
        try:
            raw_body = first_chunk + handler.rfile.read(length - len(first_chunk))
        except OSError:
            drop_connection(handler, "read timed out or failed")
            return None
        if len(raw_body) == length:
            return raw_body
        if connection_record is not None and connection_record.evicted:
            drop_connection(handler, "cut at its deadline")
            return None
        handler.close_connection = True
        handler.write_response(*error_response(400, "incomplete body"))
        return None
    finally:
        if tracker is not None:
            tracker.set_deadline(connection_record, None)
        if anonymous_slots is not None:
            anonymous_slots.release()
