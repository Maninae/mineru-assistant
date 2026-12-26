"""`GET`/`HEAD /api/chat/media/<media_id>` (app/CLAUDE.md contract #20): serve stored chat media.

- Only while chat is allowed (`requires_chat`), like every chat route; a present `Sec-Fetch-Site` other than
  same-origin/none is 403.
- 404 (the dispatcher's own body) for: an id that does not fullmatch 24 hex, no valid
  sidecar, a `document` (never served back), an upload still `pending`, and a content
  file that is a symlink, foreign, not regular, or not the sidecar's size.
- The body is streamed from an fd opened once (O_NOFOLLOW), in 64 KiB chunks, never
  whole in memory, with the SIDECAR's mime (never re-derived), `inline`,
  `no-store`, nosniff, and `Content-Security-Policy: default-src 'none'; sandbox` on
  top of the base headers (the media CSP replaces the shell CSP on this response).
- One `Range: bytes=a-b | a- | -n` gives 206 + Content-Range; several ranges (in one
  header or repeated headers), a malformed unit or an unsatisfiable range is 416 with
  `Content-Range: bytes */size`.
- Bounded, so slow readers cannot fill the connection table the unlock,
  events and SSE routes need: at most MAX_CONCURRENT_MEDIA_STREAMS responses at once
  (the next gets 503 + `Retry-After: 1`; the client retries an image or video once or
  twice), and each response must finish within MEDIA_BASE_DEADLINE_SECONDS plus its
  length at MEDIA_MIN_BYTES_PER_SECOND (the connection reaper cuts it there). With SSE's
  8 streams and the 2 upload slots that leaves 42 of the 64 connections free.

Python 3.9, stdlib only.
"""

import os
import re
import threading
import time
from typing import Dict, Optional, Tuple

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
import unlock_gate
from chat_http_responses import chat_error, is_cross_site_fetch, unknown_route
from config import CHAT_DIR
from http_helpers import StreamingResponse, apply_security_headers, error_response
from lib import chat_media_store

MEDIA_CSP = "default-src 'none'; sandbox"
STREAM_CHUNK_BYTES = 64 * 1024
RANGE_PATTERN = re.compile(r"bytes=(\d{0,19})-(\d{0,19})")
# An album of 10 photos plus a video loads at once; more than this at a time is a flood.
MAX_CONCURRENT_MEDIA_STREAMS = 12
MEDIA_STREAM_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_MEDIA_STREAMS)
MEDIA_BUSY_RETRY_AFTER_SECONDS = 1
# Deadline = base + length / floor: a 100 MiB video gets about 14 min, a 3 MB photo 83 s.
# Playback reads at the video's bitrate, and phone video is far above 1 Mbit/s.
MEDIA_BASE_DEADLINE_SECONDS = 60.0
MEDIA_MIN_BYTES_PER_SECOND = 128 * 1024


def parse_single_range(header_value: Optional[str], size: int) -> Tuple[str, Optional[Tuple[int, int]]]:
    """("full", None) | ("partial", (start, end_inclusive)) | ("unsatisfiable", None)."""
    if header_value is None:
        return "full", None
    match = RANGE_PATTERN.fullmatch(header_value.strip())
    if match is None:
        return "unsatisfiable", None
    first, last = match.group(1), match.group(2)
    if not first and not last:
        return "unsatisfiable", None
    if not first:                    # suffix: the last n bytes
        suffix = int(last)
        if suffix == 0 or size == 0:
            return "unsatisfiable", None
        return "partial", (max(0, size - suffix), size - 1)
    start = int(first)
    end = int(last) if last else size - 1
    if start >= size or (last and end < start):
        return "unsatisfiable", None
    return "partial", (start, min(end, size - 1))


def media_headers(sidecar: Dict, length: int) -> Dict[str, str]:
    headers = apply_security_headers({
        "Content-Type": sidecar["mime"],
        "Content-Length": str(length),
        "Content-Disposition": "inline",
        "Cache-Control": "no-store",
        "Accept-Ranges": "bytes",
    })
    headers["Content-Security-Policy"] = MEDIA_CSP
    return headers


def not_found():
    return error_response(404, "not found")


def media_deadline_seconds(length: int) -> float:
    return MEDIA_BASE_DEADLINE_SECONDS + length / float(MEDIA_MIN_BYTES_PER_SECOND)


def media_busy():
    status, headers, body = chat_error(503, "media busy")
    headers["Retry-After"] = str(MEDIA_BUSY_RETRY_AFTER_SECONDS)
    return status, headers, body


def handle_chat_media(match, _query, headers=None, **_kwargs):
    if not unlock_gate.chat_allowed():
        return unknown_route()
    if is_cross_site_fetch(headers):
        return chat_error(403, "forbidden")
    if CHAT_DIR is None:
        return not_found()
    sidecar = chat_media_store.read_sidecar(CHAT_DIR, match.group("media_id"))
    if sidecar is None or sidecar["kind"] == "document":
        return not_found()
    if sidecar["origin"] == "upload" and sidecar["state"] == "pending":
        return not_found()
    if not MEDIA_STREAM_SLOTS.acquire(blocking=False):
        return media_busy()
    try:
        fd, size = chat_media_store.open_content(CHAT_DIR, sidecar)
    except (OSError, PermissionError):
        MEDIA_STREAM_SLOTS.release()
        return not_found()
    except BaseException:
        MEDIA_STREAM_SLOTS.release()
        raise
    try:
        return build_media_response(sidecar, fd, size, headers)
    except BaseException:
        os.close(fd)
        MEDIA_STREAM_SLOTS.release()
        raise


def build_media_response(sidecar: Dict, fd: int, size: int, headers):
    """The 206/200 StreamingResponse (which owns `fd` and the slot from here on), or a 416 triple."""
    range_values = headers.get_all("Range") if headers is not None else None
    if range_values and len(range_values) > 1:
        outcome, byte_range = "unsatisfiable", None   # repeated Range headers: as a multi-range request
    else:
        outcome, byte_range = parse_single_range(range_values[0] if range_values else None, size)
    if outcome == "unsatisfiable":
        os.close(fd)
        MEDIA_STREAM_SLOTS.release()
        status, response_headers, body = error_response(416, "range not satisfiable")
        response_headers["Content-Range"] = "bytes */%d" % size
        return status, response_headers, body
    if outcome == "partial":
        start, end = byte_range
        response_headers = media_headers(sidecar, end - start + 1)
        response_headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
        status = 206
    else:
        start, end = 0, size - 1
        response_headers = media_headers(sidecar, size)
        status = 200

    deadline_seconds = media_deadline_seconds(end - start + 1)
    give_up_at = time.monotonic() + deadline_seconds

    def produce(write, client_gone) -> None:
        position = start
        while position <= end:
            if time.monotonic() > give_up_at:
                return   # the reaper cuts the socket too; this covers a server without a tracker
            chunk = os.pread(fd, min(STREAM_CHUNK_BYTES, end - position + 1), position)
            if not chunk:
                return   # the file shrank under us; the client sees a short body and retries
            write(chunk)
            position += len(chunk)

    released = []

    def release() -> None:
        if not released:
            released.append(True)
            os.close(fd)
            MEDIA_STREAM_SLOTS.release()

    return StreamingResponse(status, response_headers, produce, release, content_security_policy=MEDIA_CSP,
                             deadline_seconds=deadline_seconds)


handle_chat_media.requires_chat = True
handle_chat_media.wants_headers = True
