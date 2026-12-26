"""HTTP layer for the web chat (contract #19): send, pause, unlock, events, presence.

The SSE route lives in chat_stream.py. Every route here is marked `requires_chat`
(the dispatcher answers its unknown-route 404 unless `unlock_gate.chat_allowed()`),
the POSTs `requires_origin` (Origin must be present and allowlisted), and every
response is `Cache-Control: no-store`.

- `send` appends the owner's `user_msg` event FIRST, then spools the text with
  that seq, so the echo the client waits for always exists before the daemon
  can reply. Idempotent per `client_msg_id` (retries never double-send). While
  the session is locked (latest `meta.lock` in the log) it answers 423 and writes
  nothing, so a passphrase typed in the normal composer never reaches the log.
- A spool write that fails after the `user_msg` landed appends an `undelivered`
  marker; the retry that spools appends `delivered` (chat_delivery_markers.py).
- `unlock` spools a passphrase for the daemon's own lock: never logged, never in
  the event log, never echoed.
- Locks: `SEND_LOCK` serializes send's ledger check, append and spool (it may
  wait up to 2 s for the log lock); pause and unlock only take
  `SPOOL_ONLY_LOCK`, so a send stuck on the log lock never delays a Stop or an
  unlock. Order when both are needed: SEND_LOCK, then SPOOL_ONLY_LOCK.
- Logs carry route outcomes, seqs and counts only: never text, passphrases or ids.

Python 3.9, stdlib only.
"""

import logging
import threading
from typing import Dict, Optional

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path before the next import)
import chat_attachments
import unlock_gate
import chat_log_head
from chat_delivery_markers import DELIVERED_KEY, UNDELIVERED_KEY, append_marker
from chat_http_responses import (  # noqa: F401  (re-exported: tests and chat_stream use chat_endpoints.<name>)
    ALLOWED_FETCH_SITES, Response, chat_busy, chat_error, chat_json_response, is_cross_site_fetch,
    parse_json_object, rate_limited, unknown_route,
)
from chat_idempotency import ChatIdempotencyLedger, scan_log_for_seed
from chat_presence import PRESENCE
from chat_rate_limit import SlidingWindowRateLimiter
from config import CHAT_DIR
from http_helpers import is_utf8_encodable
from lib import chat_event_log
from lib import chat_media_store

logger = logging.getLogger(__name__)

EVENT_ORIGIN = "webchat"
MAX_SEND_TEXT_CHARS = 8000
MAX_PASSPHRASE_CHARS = 512
MAX_SEND_BODY_BYTES = 16 * 1024
MAX_UNLOCK_BODY_BYTES = 2 * 1024
EVENTS_LIMIT_DEFAULT = 200
EVENTS_LIMIT_MAX = 500

SEND_LIMITER = SlidingWindowRateLimiter(max_events=30, window_seconds=60)   # shared with pause
UNLOCK_LIMITER = SlidingWindowRateLimiter(max_events=5, window_seconds=60)
PRESENCE_LIMITER = SlidingWindowRateLimiter(max_events=120, window_seconds=60)


# --- Idempotency ledger (chat_idempotency.py) + log head (chat_log_head.py) -------

LEDGER = ChatIdempotencyLedger()   # send only; seeded from the log
# pause and unlock dedupe in their own ledgers, so reusing an id across routes never drops a message.
SPOOL_ONLY_LEDGERS = {"pause": ChatIdempotencyLedger(), "unlock": ChatIdempotencyLedger()}
SEND_LOCK = threading.Lock()         # send: ledger check + append + spool + markers (may wait on the log lock)
SPOOL_ONLY_LOCK = threading.Lock()   # pause/unlock: ledger check + spool (never waits on the log lock)


def seed_idempotency_ledger() -> None:
    """Startup hook (server.main when the gate is on): seed every ledger and read the log head once."""
    with SEND_LOCK:
        ensure_ledger_seeded()
    with SPOOL_ONLY_LOCK:
        ensure_spool_only_ledgers_seeded()
    if CHAT_DIR is not None:
        try:
            chat_log_head.head_for(CHAT_DIR).refresh()
        except OSError as head_error:
            logger.warning("chat: log head read failed (%s)", type(head_error).__name__)


def current_lock_state() -> Optional[str]:
    """Latest `meta.lock` in the log after an incremental refresh (None: never published)."""
    return chat_log_head.head_for(CHAT_DIR).snapshot()["lock"]


def ensure_ledger_seeded() -> None:
    """Caller holds SEND_LOCK. A failed seed is logged and retried on the next write."""
    if LEDGER.seeded or CHAT_DIR is None:
        return
    try:
        seeded_count = LEDGER.seed_from_scan(scan_log_for_seed(CHAT_DIR))
    except OSError as seed_error:
        logger.warning("chat: idempotency seed failed (%s)", type(seed_error).__name__)
        return
    logger.info("chat: idempotency ledger seeded with %d recent message ids", seeded_count)


def ensure_spool_only_ledgers_seeded() -> None:
    """Caller holds SPOOL_ONLY_LOCK. Ids the daemon already acked or still has pending count as spooled."""
    if CHAT_DIR is None or all(ledger.seeded for ledger in SPOOL_ONLY_LEDGERS.values()):
        return
    try:
        spool_only_ids = scan_log_for_seed(CHAT_DIR).spool_only_ids
    except OSError as seed_error:
        logger.warning("chat: pause/unlock seed failed (%s)", type(seed_error).__name__)
        return
    for ledger in SPOOL_ONLY_LEDGERS.values():
        if not ledger.seeded:
            ledger.seed_spool_only(spool_only_ids)


def write_marker(key: str, client_msg_id: str, entry: Dict) -> None:
    """Caller holds SEND_LOCK. Append a delivery marker and record it; a failed append is logged only."""
    try:
        append_marker(CHAT_DIR, key, client_msg_id)
    except (OSError, chat_event_log.ChatEventLogError) as marker_error:
        logger.error("chat send: %s marker for seq=%d failed (%s)", key, entry["seq"], type(marker_error).__name__)
        return
    entry["marker_open"] = key == UNDELIVERED_KEY
    LEDGER.put(client_msg_id, entry["seq"], spooled=entry["spooled"], marker_open=entry["marker_open"],
               text=entry.get("text"), attachment_ids=entry.get("attachment_ids"))
    logger.info("chat send: %s marker for seq=%d", key, entry["seq"])


# --- POST handlers --------------------------------------------------------------

def is_valid_send_text(text: object, with_attachments: bool) -> bool:
    """Phase 2 rule (1-8000 chars, not blank); with attachments the caption may be empty."""
    if not isinstance(text, str) or len(text) > MAX_SEND_TEXT_CHARS or "\x00" in text or not is_utf8_encodable(text):
        return False
    return with_attachments or bool(text.strip())


def spool_logged_send(client_msg_id: str, entry: Dict) -> None:
    """Caller holds SEND_LOCK. Spool what the log holds for this id: text, or caption + attachments.

    Attachments are marked `sent` for this id first (idempotent), then spooled with their sidecar
    fields. Raises OSError / ChatSpoolError / MediaRejected / BadAttachments on failure.
    """
    logged_text = entry.get("text")
    if not isinstance(logged_text, str):
        raise chat_spool.ChatSpoolError("no logged text")
    attachment_ids = entry.get("attachment_ids")
    if not attachment_ids:
        chat_spool.write_spool_item(CHAT_DIR, "text", client_msg_id, text=logged_text, user_msg_seq=entry["seq"])
        return
    sidecars = chat_attachments.resolve_attachments(CHAT_DIR, attachment_ids, client_msg_id)
    for sidecar in sidecars:
        chat_media_store.mark_sent(CHAT_DIR, sidecar["media_id"], client_msg_id)
    chat_spool.write_spool_item(CHAT_DIR, "media", client_msg_id, text=logged_text, user_msg_seq=entry["seq"],
                                attachments=[chat_attachments.spool_attachment(sidecar) for sidecar in sidecars])


def handle_chat_send(_match, _query, raw_body: bytes, **_kwargs) -> Response:
    """POST /api/chat/send {client_msg_id, text, attachments?} -> {ok, seq, client_msg_id, duplicate}."""
    if not unlock_gate.chat_allowed():
        return unknown_route()
    retry_after = SEND_LIMITER.try_acquire()
    if retry_after is not None:
        return rate_limited(retry_after)
    payload = parse_json_object(raw_body)
    if payload is None or not chat_spool.is_valid_client_id(payload.get("client_msg_id")):
        return chat_error(400, "bad request")
    try:
        attachment_ids = chat_attachments.parse_attachment_ids(payload)
    except chat_attachments.BadAttachments:
        return chat_error(400, chat_attachments.BAD_ATTACHMENTS)
    text = payload.get("text")
    if not is_valid_send_text(text, attachment_ids is not None):
        return chat_error(400, "bad text")
    if CHAT_DIR is None:
        return chat_error(503, "chat unavailable")
    client_msg_id = payload["client_msg_id"]
    with SEND_LOCK:
        ensure_ledger_seeded()
        entry = LEDGER.get(client_msg_id)
        if entry is not None and entry["spooled"]:
            if entry.get("marker_open"):
                write_marker(DELIVERED_KEY, client_msg_id, dict(entry))   # an earlier delivered marker failed
            return chat_json_response({"ok": True, "seq": entry["seq"], "client_msg_id": client_msg_id, "duplicate": True})
        try:
            # Fail closed: only a published "unlocked" lets text through (null = unknown = locked).
            if current_lock_state() != "unlocked":
                logger.info("chat send refused: session locked or lock state unknown")
                return chat_error(423, "session_locked")
            if entry is None:
                meta = {"client_msg_id": client_msg_id}
                if attachment_ids is not None:
                    try:
                        sidecars = chat_attachments.resolve_attachments(CHAT_DIR, attachment_ids, client_msg_id)
                    except chat_attachments.BadAttachments:
                        logger.info("chat send refused: bad attachments")
                        return chat_error(400, chat_attachments.BAD_ATTACHMENTS)
                    meta["attachments"] = [chat_attachments.user_msg_attachment(sidecar) for sidecar in sidecars]
                event = chat_event_log.append_event(CHAT_DIR, "user_msg", EVENT_ORIGIN, body=text, meta=meta)
                entry = {"seq": event["seq"], "spooled": False, "marker_open": False, "text": text,
                         "attachment_ids": attachment_ids}
                LEDGER.put(client_msg_id, entry["seq"], spooled=False, text=text, attachment_ids=attachment_ids)
            entry = dict(entry)
            # A retry of a known id spools what is already logged for it, never the retry's content.
            try:
                spool_logged_send(client_msg_id, entry)
            except (OSError, chat_spool.ChatSpoolError, chat_media_store.MediaRejected,
                    chat_attachments.BadAttachments) as spool_error:
                logger.error("chat send: spool write for seq=%d failed (%s)", entry["seq"], type(spool_error).__name__)
                if not entry.get("marker_open"):
                    write_marker(UNDELIVERED_KEY, client_msg_id, entry)
                return chat_error(500, "chat unavailable")
        except chat_event_log.ChatEventLogLockTimeout:
            logger.warning("chat send: event log lock busy; asked the client to retry")
            return chat_busy()
        except (OSError, chat_event_log.ChatEventLogError, chat_spool.ChatSpoolError) as write_error:
            logger.error("chat send failed (%s)", type(write_error).__name__)
            return chat_error(500, "chat unavailable")
        entry["spooled"] = True
        LEDGER.put(client_msg_id, entry["seq"], spooled=True, marker_open=bool(entry.get("marker_open")))
        if entry.get("marker_open"):
            write_marker(DELIVERED_KEY, client_msg_id, entry)
    logger.info("chat send: user_msg seq=%d spooled (%d attachments)", entry["seq"], len(entry.get("attachment_ids") or ()))
    return chat_json_response({"ok": True, "seq": entry["seq"], "client_msg_id": client_msg_id, "duplicate": False})


def spool_without_event(kind: str, client_msg_id: str, text: Optional[str] = None) -> Response:
    """Shared tail of pause and unlock: dedupe on the id, spool, no event, never the log lock."""
    if CHAT_DIR is None:
        return chat_error(503, "chat unavailable")
    with SPOOL_ONLY_LOCK:
        ensure_spool_only_ledgers_seeded()
        ledger = SPOOL_ONLY_LEDGERS[kind]
        if ledger.get(client_msg_id) is not None:
            return chat_json_response({"ok": True, "duplicate": True})
        try:
            chat_spool.write_spool_item(CHAT_DIR, kind, client_msg_id, text=text)
        except (OSError, chat_spool.ChatSpoolError) as write_error:
            logger.error("chat %s failed (%s)", kind, type(write_error).__name__)
            return chat_error(500, "chat unavailable")
        ledger.put(client_msg_id, None, spooled=True)
    logger.info("chat %s: spooled", kind)
    return chat_json_response({"ok": True, "duplicate": False})


def handle_chat_pause(_match, _query, raw_body: bytes, **_kwargs) -> Response:
    """POST /api/chat/pause {client_msg_id} -> {ok}. Shares the send rate limit."""
    if not unlock_gate.chat_allowed():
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
    if not unlock_gate.chat_allowed():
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
    if not unlock_gate.chat_allowed():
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
    """GET /api/chat/events?after=N&limit=M | ?tail=N -> {events, last_seq, has_more, lock, gate, log_id, head_seq}."""
    if not unlock_gate.chat_allowed():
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
        head = chat_log_head.head_for(CHAT_DIR).snapshot()
    except OSError as read_error:
        logger.error("chat events read failed (%s)", type(read_error).__name__)
        return chat_error(500, "chat unavailable")
    # The cursor only ever advances to an event the client actually received (13B).
    last_seq = max((event["seq"] for event in events), default=after_seq)
    # `gate`, `log_id` and `head_seq` (the log's real highest seq) tell the client whether, and against which
    # log, it may keep chat on the device (#22); a cache whose lastSeq is past head_seq is stale.
    return chat_json_response({
        "events": events, "last_seq": last_seq, "has_more": has_more, "lock": head["lock"],
        "gate": "on" if unlock_gate.is_gate_enabled() else "off", "log_id": head["log_id"],
        "head_seq": head["last_seq"],
    })


# Dispatcher contract attributes (see server.py).
for post_handler in (handle_chat_send, handle_chat_pause, handle_chat_unlock, handle_chat_presence):
    post_handler.requires_origin = True
    post_handler.requires_chat = True
handle_chat_send.max_body_bytes = MAX_SEND_BODY_BYTES
handle_chat_unlock.max_body_bytes = MAX_UNLOCK_BODY_BYTES
handle_chat_events.requires_chat = True
handle_chat_events.wants_headers = True
