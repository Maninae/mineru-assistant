"""`GET /api/chat/stream`: Server-Sent Events over the chat event log (contract 8).

Wire format, in order:
    retry: 3000                                  (reconnect delay hint)
    event: hello / data: {"last_seq": N, "lock": "locked"|"unlocked"|null}  (log head + session lock)
    id: <seq> / event: chat / data: <event JSON> (each log event after the start seq)
    event: hb / data: {"ts": <epoch>}            (every HEARTBEAT_SECONDS; a named event
                                                  because EventSource cannot see comments)

- Start seq = `?after=`, or the `Last-Event-ID` header when larger; neither -> the
  current end (new events only).
- The log is polled every STREAM_POLL_SECONDS; the unlock cookie is re-validated at
  every heartbeat and the stream ends when it no longer is; every stream ends after
  MAX_STREAM_SECONDS (the client reconnects with after=<last seq>).
- At most MAX_CONCURRENT_STREAMS at once; the next gets 503. Socket writes time out
  (the dispatcher sets STREAM_WRITE_TIMEOUT_SECONDS), so a stalled client frees its slot.
- Every poll tick asks whether the client closed its side, so a closed stream frees
  its slot within one tick (not at the next failed write).
- Never logs event bodies; a disconnect ends the stream quietly.

Python 3.9, stdlib only.
"""

import json
import logging
import threading
import time
from typing import Callable, Dict, Optional

import chat_endpoints
import chat_log_head
import unlock_gate
from http_helpers import StreamingResponse
from lib import chat_event_log

logger = logging.getLogger(__name__)

STREAM_POLL_SECONDS = 0.1
HEARTBEAT_SECONDS = 15.0
MAX_STREAM_SECONDS = 300.0
MAX_CONCURRENT_STREAMS = 8
STREAM_WRITE_TIMEOUT_SECONDS = 20.0
RECONNECT_HINT_MILLISECONDS = 3000
FOLLOWER_BATCH_EVENTS = 500
MAX_SEQ = 2 ** 62

SSE_HEADERS = {
    "Content-Type": "text/event-stream; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Accel-Buffering": "no",
}


class StreamSlots:
    """Counting limiter for concurrent streams (non-blocking: full means 503)."""

    def __init__(self) -> None:
        self.active_count = 0
        self.lock = threading.Lock()

    def try_acquire(self) -> bool:
        with self.lock:
            if self.active_count >= MAX_CONCURRENT_STREAMS:
                return False
            self.active_count += 1
            return True

    def release(self) -> None:
        with self.lock:
            self.active_count = max(0, self.active_count - 1)


STREAM_SLOTS = StreamSlots()


def format_sse_event(event_name: str, data: Dict, event_id: Optional[int] = None) -> bytes:
    """One SSE frame; `json.dumps` escapes newlines, so `data` is always one line."""
    id_line = "id: %d\n" % event_id if event_id is not None else ""
    data_line = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return ("%sevent: %s\ndata: %s\n\n" % (id_line, event_name, data_line)).encode("utf-8")


def parse_seq_value(raw_value: Optional[str]) -> Optional[int]:
    """A non-negative integer seq from a query value or header; None when absent or invalid."""
    if raw_value is None:
        return None
    try:
        number = int(raw_value.strip())
    except ValueError:
        return None
    return number if 0 <= number <= MAX_SEQ else None


def resolve_start_seq(query: Dict, headers, current_end: int) -> Optional[int]:
    """`after` vs `Last-Event-ID` (larger wins); current end when neither is given. None = bad after."""
    after_values = query.get("after")
    after_seq = parse_seq_value(after_values[0]) if after_values else None
    if after_values and after_seq is None:
        return None
    last_event_id = parse_seq_value(headers.get("Last-Event-ID") if headers is not None else None)
    candidates = [seq for seq in (after_seq, last_event_id) if seq is not None]
    return max(candidates) if candidates else current_end


def run_event_stream(write: Callable[[bytes], None], start_seq: int, request_headers, hello: Dict,
                     client_gone: Callable[[], bool] = lambda: False,
                     clock: Callable[[], float] = time.monotonic) -> None:
    """Write the SSE stream until the cap, a revoked cookie, or a disconnect (OSError from write)."""
    chat_dir = chat_endpoints.CHAT_DIR
    write(("retry: %d\n\n" % RECONNECT_HINT_MILLISECONDS).encode("ascii"))
    write(format_sse_event("hello", hello))
    follower = chat_event_log.EventLogFollower(chat_dir, start_seq)
    started_at = clock()
    next_heartbeat_at = started_at + HEARTBEAT_SECONDS
    while True:
        now = clock()
        if now - started_at >= MAX_STREAM_SECONDS or client_gone():
            return
        events = follower.poll(FOLLOWER_BATCH_EVENTS)
        for event in events:
            write(format_sse_event("chat", event, event_id=event["seq"]))
        if now >= next_heartbeat_at:
            if unlock_gate.is_gate_enabled() and not unlock_gate.request_has_valid_unlock_cookie(request_headers):
                logger.info("chat stream: unlock cookie no longer valid; closing")
                return
            write(format_sse_event("hb", {"ts": round(time.time(), 3)}))
            next_heartbeat_at = now + HEARTBEAT_SECONDS
        if len(events) < FOLLOWER_BATCH_EVENTS:
            time.sleep(STREAM_POLL_SECONDS)


def handle_chat_stream(_match, query: Dict, headers=None, **_kwargs):
    """GET /api/chat/stream?after=N -> StreamingResponse (or an error triple)."""
    if not unlock_gate.chat_allowed():
        return chat_endpoints.unknown_route()
    if chat_endpoints.is_cross_site_fetch(headers):
        return chat_endpoints.chat_error(403, "forbidden")
    chat_dir = chat_endpoints.CHAT_DIR
    if chat_dir is None:
        return chat_endpoints.chat_error(503, "chat unavailable")
    try:
        head = chat_log_head.head_for(chat_dir).snapshot()   # incremental: no full-file scan
        hello = {"last_seq": head["last_seq"], "lock": head["lock"]}
    except OSError as read_error:
        logger.error("chat stream: log unreadable (%s)", type(read_error).__name__)
        return chat_endpoints.chat_error(500, "chat unavailable")
    start_seq = resolve_start_seq(query, headers, hello["last_seq"])
    if start_seq is None:
        return chat_endpoints.chat_error(400, "bad after")
    if not STREAM_SLOTS.try_acquire():
        return chat_endpoints.chat_error(503, "too many streams")

    def produce(write: Callable[[bytes], None], client_gone: Callable[[], bool]) -> None:
        try:
            run_event_stream(write, start_seq, headers, hello, client_gone)
        except OSError:
            raise   # client gone or write timeout: the dispatcher ends quietly
        except Exception as stream_error:   # never let a stream crash log a traceback with event data
            logger.error("chat stream ended on %s", type(stream_error).__name__)

    return StreamingResponse(200, dict(SSE_HEADERS), produce, STREAM_SLOTS.release)


handle_chat_stream.requires_chat = True
handle_chat_stream.wants_headers = True
