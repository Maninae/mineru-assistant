"""`POST /api/chat/upload?kind=<kind>[&name=<urlenc>][&duration=<float>]` (Phase 3 contract section 2).

The body is raw bytes (`Content-Type: application/octet-stream`, exactly), streamed by
the dispatcher's `streams_body` path straight into `<chat_dir>/media/.tmp/<random>.part`
(0600, O_EXCL|O_NOFOLLOW): never buffered in memory. Then `chat_media_store.finalize_upload`
sniffs it from its bytes, converts photos to JPEG, and writes a `pending` sidecar.

Refusals before a single body byte is read, in this order:
  400 bad query, 400 empty body, 413 declared length over the kind's cap,
  423 session not `unlocked` (same fail-closed rule as send),
  503 + Retry-After 2 when 2 uploads are already in flight,
  429 + Retry-After over 60 uploads in 10 minutes, 507 under 5 GiB free,
  507 `{"error":"too many unsent uploads"}` when never-sent uploads would hold more than
  PENDING_BUDGET_BYTES (1 GiB) with this one, after the oldest ones past a 10-minute grace
  were reclaimed; 507 `{"error":"media store full"}` past STORE_HARD_CEILING_BYTES (8 GiB)
  for the whole store (`lib/chat_media_admission.py`).
Then: client gone mid-body -> no response (temp removed); a failed disk write -> 500
(temp removed; the dispatcher closes the connection); content rejected ->
400 {"error":"unsupported","reason":...}; 200 with the sidecar's public fields.

Logs carry kind, a size bucket, the outcome and at most a 6-char id prefix: never names, bytes or captions.

Python 3.9, stdlib only.
"""

import logging
import os
import re
import secrets
import threading
import time
from typing import Dict, Optional

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
import unlock_gate
from chat_endpoints import current_lock_state
from chat_http_responses import Response, chat_error, chat_json_response, rate_limited, unknown_route
from chat_rate_limit import SlidingWindowRateLimiter
from config import CHAT_DIR
from lib import chat_media_store

logger = logging.getLogger(__name__)

UPLOAD_CONTENT_TYPE = "application/octet-stream"
MAX_CONCURRENT_UPLOADS = 2
UPLOAD_LIMITER = SlidingWindowRateLimiter(max_events=60, window_seconds=600)
UPLOAD_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_UPLOADS)
CONCURRENCY_RETRY_AFTER_SECONDS = 2
MIN_FREE_BYTES = 5 * 1024 * 1024 * 1024
MAX_DURATION_HINT_SECONDS = 24 * 3600.0
# ASCII digits with an optional fraction: no exponents, `_` separators, signs or non-ASCII digits.
DURATION_HINT_PATTERN = re.compile(r"[0-9]{1,6}(\.[0-9]{1,6})?")
MAX_NAME_PARAM_CHARS = 1024
SIZE_BUCKETS = ((64 * 1024, "<64K"), (1024 * 1024, "<1M"), (10 * 1024 * 1024, "<10M"), (100 * 1024 * 1024, "<100M"))
PUBLIC_FIELDS = ("media_id", "kind", "mime", "size", "width", "height", "duration_s", "name")


def size_bucket(size: int) -> str:
    for limit, label in SIZE_BUCKETS:
        if size < limit:
            return label
    return ">=100M"


def single_query_value(query: Dict, key: str) -> Optional[str]:
    """The one value of `key`, None when absent; raises ValueError when repeated."""
    values = query.get(key)
    if not values:
        return None
    if len(values) != 1:
        raise ValueError(key)
    return values[0]


def parse_upload_query(query: Dict):
    """(kind, name, duration_hint) or None for a bad query."""
    try:
        kind = single_query_value(query, "kind")
        name = single_query_value(query, "name")
        duration_text = single_query_value(query, "duration")
    except ValueError:
        return None
    if kind not in chat_media_store.UPLOAD_INPUT_CAPS:
        return None
    if kind != "document":
        name = None
    elif name is None or len(name) > MAX_NAME_PARAM_CHARS or chat_media_store.sanitize_document_name(name) is None:
        return None
    duration_hint = None
    if duration_text is not None:
        if DURATION_HINT_PATTERN.fullmatch(duration_text) is None:
            return None
        duration_hint = float(duration_text)
        # The stored value is rounded to 3 places: anything that rounds to 0 is no duration at all.
        if not 0 < round(duration_hint, 3) <= MAX_DURATION_HINT_SECONDS:
            return None
    return kind, name, duration_hint


ROOM_REFUSALS = {
    "pending_full": ("unsent uploads at their byte ceiling", "too many unsent uploads"),
    "store_full": ("media store at its hard ceiling", "media store full"),
}


def room_refusal(incoming_bytes: int) -> Optional[Response]:
    """A 507 when the store has no room for `incoming_bytes` (reclaiming stale pending uploads first), else None."""
    verdict = chat_media_store.admit_upload(CHAT_DIR, incoming_bytes, time.time(),
                                            chat_media_store.PENDING_BUDGET_BYTES,
                                            chat_media_store.STORE_HARD_CEILING_BYTES)
    if verdict is None:
        return None
    log_text, error = ROOM_REFUSALS[verdict]
    logger.warning("chat upload refused: %s", log_text)
    return chat_error(507, error)


def free_space_is_low() -> bool:
    try:
        return chat_media_store.free_bytes_on(CHAT_DIR) < MIN_FREE_BYTES
    except OSError:
        return True


def handle_chat_upload(_match, query: Dict, body=None, **_kwargs) -> Optional[Response]:
    """Streamed upload; returns None when the client vanished mid-body (no response is written)."""
    if not unlock_gate.is_gate_enabled():
        return unknown_route()
    parsed = parse_upload_query(query)
    if parsed is None:
        return chat_error(400, "bad request")
    kind, name, duration_hint = parsed
    if body.length <= 0:
        return chat_error(400, "empty body")
    if body.length > chat_media_store.UPLOAD_INPUT_CAPS[kind]:
        logger.info("chat upload refused: %s %s over the cap", kind, size_bucket(body.length))
        return chat_error(413, "too large")
    if CHAT_DIR is None:
        return chat_error(503, "chat unavailable")
    if current_lock_state() != "unlocked":
        logger.info("chat upload refused: session locked or lock state unknown")
        return chat_error(423, "session_locked")
    if not UPLOAD_SLOTS.acquire(blocking=False):
        status, headers, response_body = chat_error(503, "uploads busy")
        headers["Retry-After"] = str(CONCURRENCY_RETRY_AFTER_SECONDS)
        return status, headers, response_body
    try:
        retry_after = UPLOAD_LIMITER.try_acquire()
        if retry_after is not None:
            return rate_limited(retry_after)
        if free_space_is_low():
            logger.warning("chat upload refused: low disk space")
            return chat_error(507, "insufficient storage")
        refusal = room_refusal(body.length)
        if refusal is not None:
            return refusal
        return receive_and_finalize(body, kind, name, duration_hint)
    finally:
        UPLOAD_SLOTS.release()


def receive_and_finalize(body, kind: str, name: Optional[str], duration_hint: Optional[float]) -> Optional[Response]:
    try:
        chat_media_store.ensure_media_dir(CHAT_DIR)
    except OSError as dir_error:
        logger.error("chat upload: media dir unusable (%s)", type(dir_error).__name__)
        return chat_error(500, "chat unavailable")
    temp_path = chat_media_store.temp_dir_of(CHAT_DIR) / ("%s.part" % secrets.token_hex(12))
    try:
        fd = os.open(str(temp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            complete = body.read_into(fd)
            if complete:
                os.fsync(fd)   # durable before finalize_upload writes the sidecar that vouches for it
        finally:
            os.close(fd)
        if not complete:
            logger.info("chat upload: %s body incomplete; dropped", kind)
            return None
        sidecar = chat_media_store.finalize_upload(CHAT_DIR, temp_path, kind, name, duration_hint)
    except chat_media_store.MediaRejected as rejected:
        logger.info("chat upload rejected: %s %s (%s)", kind, size_bucket(body.length), rejected.reason)
        return chat_json_response({"error": "unsupported", "reason": rejected.reason}, status=400)
    except (OSError, ValueError) as write_error:
        logger.error("chat upload failed (%s)", type(write_error).__name__)
        return chat_error(500, "chat unavailable")
    finally:
        chat_media_store.remove_quietly(temp_path)
    logger.info("chat upload stored: %s %s id=%s", kind, size_bucket(sidecar["size"]), sidecar["media_id"][:6])
    payload = {"ok": True}
    payload.update({key: sidecar[key] for key in PUBLIC_FIELDS})
    return chat_json_response(payload)


handle_chat_upload.streams_body = True
handle_chat_upload.requires_gate = True
handle_chat_upload.requires_origin = True
handle_chat_upload.required_content_type = UPLOAD_CONTENT_TYPE
