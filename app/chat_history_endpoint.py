"""`GET /api/chat/history`: one page of older chat, merged from the live log and imported transcripts.

Query (strict; anything else is 400):
    before_seq=<ASCII digits, 0..2^53>            required: live rows with seq < this
    before_ts=<decimal>&before_hid=<24 lowercase hex>  both or neither: imported rows with
                                                  (ts, hid) < (before_ts, before_hid)
    limit=<1..100>                                default 50
Response 200:
    {"items": [...oldest first...], "next": {"before_seq", "before_ts", "before_hid"}, "has_more": bool}

- Two sources, each newest first in its own order: live (`chat_history_sources`: events.jsonl +
  archives) and imported (`lib/chat_history_store`, written only by the import CLI). Merged by ts
  (tie: live first), newest first, until `limit` items or MAX_PAGE_BYTES of serialized items
  (always at least one), then returned oldest first.
- `next` moves each cursor past what was returned and keeps the request's value for a source that
  contributed nothing, so paging never skips or repeats a row.
- Live items are the stored event objects unchanged; imported ones are event-shaped with
  `origin: "import"`, a `hid` and no `seq`. Bodies are untrusted text: the server never renders
  them (JSON with `ensure_ascii`, nosniff, no-store); the client shows them escaped or through
  DOMPurify.
- Guards as `GET /api/chat/events` (contract #19): `requires_gate`, Host allowlist, the
  `Sec-Fetch-Site` rule, no-store, never exempt; one global limiter (60 a minute -> 429). A spent
  cold-parse budget is 503 + Retry-After 1. Logs carry counts and outcomes only.

Python 3.9, stdlib only.
"""

import collections
import json
import logging
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import chat_spool  # noqa: F401  (anchors `lib/` on sys.path)
import unlock_gate
from chat_history_sources import HistoryBusy, HistorySourceReader, HistoryUnavailable, Row
from chat_http_responses import Response, chat_busy, chat_error, is_cross_site_fetch, rate_limited, unknown_route
from chat_rate_limit import SlidingWindowRateLimiter
from config import CHAT_DIR
from http_helpers import apply_security_headers
from lib.chat_history_store import ImportedHistoryCache

logger = logging.getLogger(__name__)

LIMIT_DEFAULT = 50
LIMIT_MAX = 100
MAX_BEFORE_SEQ = 2 ** 53
MAX_PAGE_BYTES = 2 * 1024 * 1024
ALLOWED_PARAMS = frozenset({"before_seq", "before_ts", "before_hid", "limit"})
SEQ_PATTERN = re.compile(r"[0-9]{1,16}")
LIMIT_PATTERN = re.compile(r"[0-9]{1,3}")
TS_PATTERN = re.compile(r"[0-9]{1,17}(?:\.[0-9]{1,17})?")
HID_PATTERN = re.compile(r"[0-9a-f]{24}")
IMPORT_ORIGIN = "import"

HISTORY_LIMITER = SlidingWindowRateLimiter(max_events=60, window_seconds=60)
SOURCE_READER = HistorySourceReader()
IMPORTED_CACHE = ImportedHistoryCache()

HistoryCursor = collections.namedtuple("HistoryCursor", "before_seq before_ts before_hid limit")


def single_value(query: Dict, name: str) -> Tuple[bool, Optional[str]]:
    """(ok, value): absent is (True, None); repeated is (False, None)."""
    values = query.get(name)
    if values is None:
        return True, None
    if len(values) != 1:
        return False, None
    return True, values[0]


def parse_history_query(query: Dict) -> Optional[HistoryCursor]:
    """The cursor, or None for any query the module docstring does not allow."""
    if not set(query) <= ALLOWED_PARAMS:
        return None
    parsed = {}
    for name in ALLOWED_PARAMS:
        ok, parsed[name] = single_value(query, name)
        if not ok:
            return None
    raw_seq, raw_ts, raw_hid, raw_limit = (parsed["before_seq"], parsed["before_ts"], parsed["before_hid"],
                                           parsed["limit"])
    if raw_seq is None or SEQ_PATTERN.fullmatch(raw_seq) is None or int(raw_seq) > MAX_BEFORE_SEQ:
        return None
    limit = LIMIT_DEFAULT
    if raw_limit is not None:
        if LIMIT_PATTERN.fullmatch(raw_limit) is None or not 1 <= int(raw_limit) <= LIMIT_MAX:
            return None
        limit = int(raw_limit)
    if (raw_ts is None) != (raw_hid is None):
        return None
    before_ts = None
    if raw_ts is not None:
        if TS_PATTERN.fullmatch(raw_ts) is None or HID_PATTERN.fullmatch(raw_hid) is None:
            return None
        before_ts = float(raw_ts)
    return HistoryCursor(int(raw_seq), before_ts, raw_hid, limit)


def imported_item(entry: Dict) -> Dict:
    """An imported transcript entry in event shape (no seq)."""
    return {
        "type": "user_msg" if entry["role"] == "owner" else "bubble_final",
        "origin": IMPORT_ORIGIN,
        "ts": entry["ts"],
        "hid": entry["hid"],
        "body": entry["body"],
        "meta": {"imported": True, "excerpt": entry["excerpt"], "media_kind": entry["media_kind"]},
    }


def serialize(item: Dict) -> str:
    return json.dumps(item, ensure_ascii=True, separators=(",", ":"))


def merge_newest_first(live_rows: List[Row], imported_entries: List[Dict],
                       limit: int) -> Tuple[List[Tuple[Dict, int]], bool, List[Dict], List[int]]:
    """(chosen (item, size) newest first, has_more, chosen imported entries, chosen live seqs)."""
    chosen: List[Tuple[Dict, int]] = []
    chosen_imported: List[Dict] = []
    chosen_seqs: List[int] = []
    live_index = imported_index = 0
    page_bytes = 0
    while len(chosen) < limit and (live_index < len(live_rows) or imported_index < len(imported_entries)):
        take_live = imported_index >= len(imported_entries) or (
            live_index < len(live_rows) and live_rows[live_index][1] >= imported_entries[imported_index]["ts"])
        if take_live:
            seq, _, raw_line = live_rows[live_index]
            item = json.loads(raw_line.decode("utf-8"))
        else:
            item = imported_item(imported_entries[imported_index])
        size = len(serialize(item))
        if chosen and page_bytes + size > MAX_PAGE_BYTES:
            break
        page_bytes += size
        chosen.append((item, size))
        if take_live:
            chosen_seqs.append(seq)
            live_index += 1
        else:
            chosen_imported.append(imported_entries[imported_index])
            imported_index += 1
    has_more = live_index < len(live_rows) or imported_index < len(imported_entries)
    return chosen, has_more, chosen_imported, chosen_seqs


def build_history_page(chat_dir: Path, cursor: HistoryCursor, reader: HistorySourceReader,
                       imported_cache: ImportedHistoryCache) -> Dict:
    """One page (shape in the module docstring). Raises HistoryBusy / HistoryUnavailable / OSError."""
    want = cursor.limit + 1   # one extra from each source tells us whether more exists
    live_rows = reader.newest_live_before(chat_dir, cursor.before_seq, want)
    imported_entries = imported_cache.get(chat_dir).newest_before(cursor.before_ts, cursor.before_hid, want)
    chosen, has_more, chosen_imported, chosen_seqs = merge_newest_first(live_rows, imported_entries, cursor.limit)
    next_cursor = {
        "before_seq": min(chosen_seqs) if chosen_seqs else cursor.before_seq,
        "before_ts": chosen_imported[-1]["ts"] if chosen_imported else cursor.before_ts,
        "before_hid": chosen_imported[-1]["hid"] if chosen_imported else cursor.before_hid,
    }
    return {"items": [item for item, _ in reversed(chosen)], "next": next_cursor, "has_more": has_more,
            "live_count": len(chosen_seqs), "imported_count": len(chosen_imported)}


def history_json_response(payload: Dict) -> Response:
    """ASCII JSON (a stray lone surrogate in a stored event can never break encoding), no-store."""
    body = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(body)),
        "Cache-Control": "no-store",
    }
    return 200, apply_security_headers(headers), body


def handle_chat_history(_match, query: Dict, headers=None, **_kwargs) -> Response:
    """GET /api/chat/history?before_seq=N[&before_ts=T&before_hid=H][&limit=L] -> one page."""
    if not unlock_gate.is_gate_enabled():
        return unknown_route()
    if is_cross_site_fetch(headers):
        return chat_error(403, "forbidden")
    retry_after = HISTORY_LIMITER.try_acquire()
    if retry_after is not None:
        return rate_limited(retry_after)
    cursor = parse_history_query(query)
    if cursor is None:
        return chat_error(400, "bad history query")
    if CHAT_DIR is None:
        return chat_error(503, "chat unavailable")
    try:
        page = build_history_page(CHAT_DIR, cursor, SOURCE_READER, IMPORTED_CACHE)
    except HistoryBusy:
        logger.info("chat history: cold archive budget spent; asked the client to retry")
        return chat_busy()
    except (HistoryUnavailable, OSError) as read_error:
        logger.error("chat history read failed (%s)", type(read_error).__name__)
        return chat_error(500, "chat unavailable")
    live_count, imported_count = page.pop("live_count"), page.pop("imported_count")
    logger.info("chat history: %d live, %d imported, has_more=%s", live_count, imported_count, page["has_more"])
    return history_json_response(page)


handle_chat_history.requires_gate = True
handle_chat_history.wants_headers = True
handle_chat_history.keep_blank_query_values = True   # `?limit=` is 400, not "absent"
