"""HTTP layer for the web chat (contract #19): send, pause, unlock, events, presence.

The SSE route lives in chat_stream.py. Every route here is marked `requires_gate`
(the dispatcher answers its unknown-route 404 while the passphrase gate is off),
the POSTs `requires_origin` (Origin must be present and allowlisted), and every
response is `Cache-Control: no-store`.

- `send` appends the owner's `user_msg` event FIRST, then spools the text with
  that seq, so the echo the client waits for always exists before the daemon
  can reply. Idempotent per `client_msg_id` (retries never double-send). While
  the session is locked (latest `meta.lock` in the log) it answers 423 and writes
  nothing, so a passphrase typed in the normal composer never reaches the log.
- `unlock` spools a passphrase for the daemon's own lock: never logged, never in
  the event log, never echoed.
- Logs carry route outcomes, seqs and counts only: never text, passphrases or ids.

Python 3.9, stdlib only.
"""

import json
import logging
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path before the next import)
import unlock_gate
import chat_log_head
from chat_idempotency import ChatIdempotencyLedger
from chat_presence import PRESENCE
from chat_rate_limit import SlidingWindowRateLimiter
from config import CHAT_DIR
from http_helpers import DEFAULT_TEXT_ENCODING, apply_security_headers, error_response, is_utf8_encodable
from lib import chat_event_log

logger = logging.getLogger(__name__)

Response = Tuple[int, Dict[str, str], bytes]

EVENT_ORIGIN = "webchat"
MAX_SEND_TEXT_CHARS = 8000
MAX_PASSPHRASE_CHARS = 512
MAX_SEND_BODY_BYTES = 16 * 1024
MAX_UNLOCK_BODY_BYTES = 2 * 1024
EVENTS_LIMIT_DEFAULT = 200
EVENTS_LIMIT_MAX = 500
ALLOWED_FETCH_SITES = frozenset({"same-origin", "none"})

SEND_LIMITER = SlidingWindowRateLimiter(max_events=30, window_seconds=60)   # shared with pause
UNLOCK_LIMITER = SlidingWindowRateLimiter(max_events=5, window_seconds=60)
PRESENCE_LIMITER = SlidingWindowRateLimiter(max_events=120, window_seconds=60)


# --- Responses ------------------------------------------------------------------

def chat_json_response(payload: Dict, status: int = 200) -> Response:
    """JSON response that is never cached."""
    body = json.dumps(payload, ensure_ascii=False).encode(DEFAULT_TEXT_ENCODING)
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(body)),
        "Cache-Control": "no-store",
    }
    return status, apply_security_headers(headers), body


def chat_error(status: int, message: str) -> Response:
    return chat_json_response({"error": message}, status=status)


def rate_limited(retry_after: int) -> Response:
    status, headers, body = chat_error(429, "too many requests")
    headers["Retry-After"] = str(retry_after)
    return status, headers, body


def chat_busy() -> Response:
    """503 for a log lock held past its wait deadline; the client retries with the same id."""
    status, headers, body = chat_error(503, "chat busy")
    headers["Retry-After"] = "1"
    return status, headers, body


def unknown_route() -> Response:
    """Byte-identical to the dispatcher's own 404 (gate off must look like no route)."""
    return error_response(404, "not found")


def is_cross_site_fetch(headers) -> bool:
    """A present Sec-Fetch-Site other than same-origin/none means another site asked."""
    fetch_site = headers.get("Sec-Fetch-Site") if headers is not None else None
    return fetch_site is not None and fetch_site.strip().lower() not in ALLOWED_FETCH_SITES


def parse_json_object(raw_body: bytes) -> Optional[Dict]:
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):   # RecursionError: deeply nested arrays
        return None
    return payload if isinstance(payload, dict) else None


# --- Idempotency ledger (chat_idempotency.py) + log head (chat_log_head.py) -------

LEDGER = ChatIdempotencyLedger()   # send only; seeded from the log
# pause and unlock dedupe in their own ledgers, so reusing an id across routes never drops a message.
SPOOL_ONLY_LEDGERS = {"pause": ChatIdempotencyLedger(), "unlock": ChatIdempotencyLedger()}
# Serializes ledger checks with the append + spool they guard.
SPOOL_LOCK = threading.Lock()


def seed_idempotency_ledger() -> None:
    """Startup hook (server.main when the gate is on): seed the ledger and read the log head once."""
    with SPOOL_LOCK:
        ensure_ledger_seeded()
    if CHAT_DIR is not None:
        try:
            chat_log_head.head_for(CHAT_DIR).refresh()
        except OSError as head_error:
            logger.warning("chat: log head read failed (%s)", type(head_error).__name__)


def current_lock_state() -> Optional[str]:
    """Latest `meta.lock` in the log after an incremental refresh (None: never published)."""
    return chat_log_head.head_for(CHAT_DIR).snapshot()["lock"]


def ensure_ledger_seeded() -> None:
    """Caller holds SPOOL_LOCK. A failed seed is logged and retried on the next write."""
    if LEDGER.seeded or CHAT_DIR is None:
        return
    try:
        seeded_count = LEDGER.seed_from_log(CHAT_DIR)
    except OSError as seed_error:
        logger.warning("chat: idempotency seed failed (%s)", type(seed_error).__name__)
        return
    logger.info("chat: idempotency ledger seeded with %d recent message ids", seeded_count)


# --- POST handlers --------------------------------------------------------------

def handle_chat_send(_match, _query, raw_body: bytes, **_kwargs) -> Response:
    """POST /api/chat/send {client_msg_id, text} -> {ok, seq, client_msg_id, duplicate}."""
    if not unlock_gate.is_gate_enabled():
        return unknown_route()
    retry_after = SEND_LIMITER.try_acquire()
    if retry_after is not None:
        return rate_limited(retry_after)
    payload = parse_json_object(raw_body)
    if payload is None or not chat_spool.is_valid_client_id(payload.get("client_msg_id")):
        return chat_error(400, "bad request")
    text = payload.get("text")
    if (not isinstance(text, str) or not text.strip() or len(text) > MAX_SEND_TEXT_CHARS or "\x00" in text
            or not is_utf8_encodable(text)):
        return chat_error(400, "bad text")
    if CHAT_DIR is None:
        return chat_error(503, "chat unavailable")
    client_msg_id = payload["client_msg_id"]
    with SPOOL_LOCK:
        ensure_ledger_seeded()
        entry = LEDGER.get(client_msg_id)
        if entry is not None and entry["spooled"]:
            return chat_json_response({"ok": True, "seq": entry["seq"], "client_msg_id": client_msg_id, "duplicate": True})
        try:
            # Fail closed: only a published "unlocked" lets text through (null = unknown = locked).
            if current_lock_state() != "unlocked":
                logger.info("chat send refused: session locked or lock state unknown")
                return chat_error(423, "session_locked")
            if entry is None:
                event = chat_event_log.append_event(
                    CHAT_DIR, "user_msg", EVENT_ORIGIN, body=text, meta={"client_msg_id": client_msg_id},
                )
                entry = {"seq": event["seq"], "spooled": False}
                LEDGER.put(client_msg_id, entry["seq"], spooled=False)
            chat_spool.write_spool_item(CHAT_DIR, "text", client_msg_id, text=text, user_msg_seq=entry["seq"])
        except chat_event_log.ChatEventLogLockTimeout:
            logger.warning("chat send: event log lock busy; asked the client to retry")
            return chat_busy()
        except (OSError, chat_event_log.ChatEventLogError, chat_spool.ChatSpoolError) as write_error:
            logger.error("chat send failed (%s)", type(write_error).__name__)
            return chat_error(500, "chat unavailable")
        LEDGER.put(client_msg_id, entry["seq"], spooled=True)
    logger.info("chat send: user_msg seq=%d spooled", entry["seq"])
    return chat_json_response({"ok": True, "seq": entry["seq"], "client_msg_id": client_msg_id, "duplicate": False})


def spool_without_event(kind: str, client_msg_id: str, text: Optional[str] = None) -> Response:
    """Shared tail of pause and unlock: dedupe on the id, spool, no event."""
    if CHAT_DIR is None:
        return chat_error(503, "chat unavailable")
    with SPOOL_LOCK:
        ledger = SPOOL_ONLY_LEDGERS[kind]
        if ledger.get(client_msg_id) is not None:
            return chat_json_response({"ok": True, "duplicate": True})
        try:
            chat_spool.write_spool_item(CHAT_DIR, kind, client_msg_id, text=text)
        except chat_event_log.ChatEventLogLockTimeout:   # spool-only today; kept so a future log write maps the same
            logger.warning("chat %s: event log lock busy; asked the client to retry", kind)
            return chat_busy()
        except (OSError, chat_spool.ChatSpoolError) as write_error:
            logger.error("chat %s failed (%s)", kind, type(write_error).__name__)
            return chat_error(500, "chat unavailable")
        ledger.put(client_msg_id, None, spooled=True)
    logger.info("chat %s: spooled", kind)
    return chat_json_response({"ok": True, "duplicate": False})


def handle_chat_pause(_match, _query, raw_body: bytes, **_kwargs) -> Response:
    """POST /api/chat/pause {client_msg_id} -> {ok}. Shares the send rate limit."""
    if not unlock_gate.is_gate_enabled():
        return unknown_route()
    retry_after = SEND_LIMITER.try_acquire()
    if retry_after is not None:
        return rate_limited(retry_after)
    payload = parse_json_object(raw_body)
    if payload is None or not chat_spool.is_valid_client_id(payload.get("client_msg_id")):
        return chat_error(400, "bad request")
    return spool_without_event("pause", payload["client_msg_id"])


def handle_chat_unlock(_match, _query, raw_body: bytes, **_kwargs) -> Response:
    """POST /api/chat/unlock {client_msg_id, passphrase} -> {ok}. The passphrase is never logged."""
    if not unlock_gate.is_gate_enabled():
        return unknown_route()
    retry_after = UNLOCK_LIMITER.try_acquire()
    if retry_after is not None:
        return rate_limited(retry_after)
    payload = parse_json_object(raw_body)
    if payload is None or not chat_spool.is_valid_client_id(payload.get("client_msg_id")):
        return chat_error(400, "bad request")
    passphrase = payload.get("passphrase")
    if (not isinstance(passphrase, str) or not passphrase or len(passphrase) > MAX_PASSPHRASE_CHARS
            or not is_utf8_encodable(passphrase)):
        return chat_error(400, "bad passphrase")
    return spool_without_event("unlock", payload["client_msg_id"], text=passphrase)


def handle_chat_presence(_match, _query, raw_body: bytes, **_kwargs) -> Response:
    """POST /api/chat/presence {client_id, visible} -> {ok}."""
    if not unlock_gate.is_gate_enabled():
        return unknown_route()
    retry_after = PRESENCE_LIMITER.try_acquire()
    if retry_after is not None:
        return rate_limited(retry_after)
    payload = parse_json_object(raw_body)
    if (payload is None or not chat_spool.is_valid_client_id(payload.get("client_id"))
            or not isinstance(payload.get("visible"), bool)):
        return chat_error(400, "bad request")
    PRESENCE.record(payload["client_id"], payload["visible"])
    return chat_json_response({"ok": True})


# --- GET handler ----------------------------------------------------------------

def parse_bounded_int(query: Dict, name: str, default: Optional[int], low: int, high: int) -> Optional[int]:
    """One integer query param in [low, high]; the default when absent; None when invalid."""
    values = query.get(name)
    if not values:
        return default
    try:
        number = int(values[0])
    except ValueError:
        return None
    return number if low <= number <= high else None


def handle_chat_events(_match, query: Dict, headers=None, **_kwargs) -> Response:
    """GET /api/chat/events?after=N&limit=M | ?tail=N -> {events, last_seq, has_more}."""
    if not unlock_gate.is_gate_enabled():
        return unknown_route()
    if is_cross_site_fetch(headers):
        return chat_error(403, "forbidden")
    if CHAT_DIR is None:
        return chat_error(503, "chat unavailable")
    try:
        if "tail" in query:
            tail_count = parse_bounded_int(query, "tail", None, 1, EVENTS_LIMIT_MAX)
            if tail_count is None:
                return chat_error(400, "bad tail")
            events, has_more, after_seq = chat_event_log.read_tail(CHAT_DIR, tail_count), False, 0
        else:
            after_seq = parse_bounded_int(query, "after", 0, 0, 2 ** 62)
            limit = parse_bounded_int(query, "limit", EVENTS_LIMIT_DEFAULT, 1, EVENTS_LIMIT_MAX)
            if after_seq is None or limit is None:
                return chat_error(400, "bad after or limit")
            events, has_more = chat_event_log.read_events_after(CHAT_DIR, after_seq, limit)
        lock = current_lock_state()
    except OSError as read_error:
        logger.error("chat events read failed (%s)", type(read_error).__name__)
        return chat_error(500, "chat unavailable")
    # The cursor only ever advances to an event the client actually received (13B).
    last_seq = max((event["seq"] for event in events), default=after_seq)
    return chat_json_response({"events": events, "last_seq": last_seq, "has_more": has_more, "lock": lock})


# Dispatcher contract attributes (see server.py).
for post_handler in (handle_chat_send, handle_chat_pause, handle_chat_unlock, handle_chat_presence):
    post_handler.requires_origin = True
    post_handler.requires_gate = True
handle_chat_send.max_body_bytes = MAX_SEND_BODY_BYTES
handle_chat_unlock.max_body_bytes = MAX_UNLOCK_BODY_BYTES
handle_chat_events.requires_gate = True
handle_chat_events.wants_headers = True
