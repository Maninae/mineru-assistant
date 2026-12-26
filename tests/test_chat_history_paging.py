#!/usr/bin/env python3
"""`GET /api/chat/history` (paging older chat): params, both sources, the merge, caps, caching, guards.

All conversation text is synthetic.

Run: python3 -m pytest tests/test_chat_history_paging.py -q
"""

import json
import os
import random
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

import chat_history_endpoint as endpoint  # noqa: E402
import chat_history_sources as sources  # noqa: E402
from lib import chat_event_log  # noqa: E402
from lib import chat_history_store as store  # noqa: E402
from test_chat_endpoints import ChatHttpTestBase  # noqa: E402


@pytest.fixture
def chat_dir(tmp_path):
    directory = tmp_path / "chat"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    return directory


def event(seq, event_type="user_msg", ts=None, body="words", meta=None, origin="webchat"):
    record = {"v": 1, "seq": seq, "ts": float(seq) if ts is None else ts, "type": event_type, "origin": origin}
    if body is not None:
        record["body"] = body
    if meta:
        record["meta"] = meta
    return record


def write_jsonl(path: Path, events):
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        for record in events:
            handle.write(json.dumps(record) + "\n")


def write_live(chat_dir, events):
    write_jsonl(chat_dir / chat_event_log.LOG_FILENAME, events)


def write_archive(chat_dir, events, name=None):
    archive_dir = chat_dir / chat_event_log.ARCHIVE_DIRNAME
    if not archive_dir.exists():
        archive_dir.mkdir(mode=0o700)
    name = name or "events-20260101-000000-seq%d.jsonl" % max(record["seq"] for record in events)
    write_jsonl(archive_dir / name, events)
    return archive_dir / name


def imported(ts, body="old words", role="owner", **extra):
    record = {"v": 1, "hid": store.make_hid("2026-01-01", "00:00", int(ts), role, body), "ts": float(ts),
              "role": role, "body": body, "excerpt": False, "media_kind": None, "source_date": "2026-01-01"}
    record.update(extra)
    return record


def write_imported(chat_dir, entries):
    store.ensure_history_dir(chat_dir)
    with store.history_write_lock(chat_dir):
        store.write_imported(chat_dir, entries)


def page(chat_dir, before_seq, limit=50, before_ts=None, before_hid=None, reader=None, cache=None):
    cursor = endpoint.HistoryCursor(before_seq, before_ts, before_hid, limit)
    return endpoint.build_history_page(chat_dir, cursor, reader or sources.HistorySourceReader(),
                                       cache or store.ImportedHistoryCache())


def walk_all(chat_dir, start_seq, limit):
    reader, cache = sources.HistorySourceReader(), store.ImportedHistoryCache()
    collected = []
    cursor = endpoint.HistoryCursor(start_seq, None, None, limit)
    for _ in range(10000):
        result = endpoint.build_history_page(chat_dir, cursor, reader, cache)
        collected = result["items"] + collected
        if not result["has_more"]:
            return collected
        following = result["next"]
        cursor = endpoint.HistoryCursor(following["before_seq"], following["before_ts"], following["before_hid"], limit)
    raise AssertionError("paging never ended")


# --- params -------------------------------------------------------------------------

@pytest.mark.parametrize("query", [
    {"before_seq": ["10"]},
    {"before_seq": ["0"], "limit": ["1"]},
    {"before_seq": ["9007199254740992"], "limit": ["100"]},
    {"before_seq": ["5"], "before_ts": ["1767000000.123"], "before_hid": ["0123456789abcdef01234567"]},
])
def test_valid_queries(query):
    assert endpoint.parse_history_query(query) is not None


@pytest.mark.parametrize("query", [
    {},
    {"limit": ["5"]},
    {"before_seq": ["-1"]},
    {"before_seq": ["+1"]},
    {"before_seq": ["1.0"]},
    {"before_seq": ["9007199254740993"]},
    {"before_seq": ["\u0661"]},
    {"before_seq": ["1", "2"]},
    {"before_seq": ["1"], "limit": ["0"]},
    {"before_seq": ["1"], "limit": ["101"]},
    {"before_seq": ["1"], "limit": ["5x"]},
    {"before_seq": ["1"], "before_ts": ["1.5"]},
    {"before_seq": ["1"], "before_hid": ["0123456789abcdef01234567"]},
    {"before_seq": ["1"], "before_ts": ["nan"], "before_hid": ["0123456789abcdef01234567"]},
    {"before_seq": ["1"], "before_ts": ["inf"], "before_hid": ["0123456789abcdef01234567"]},
    {"before_seq": ["1"], "before_ts": ["1e400"], "before_hid": ["0123456789abcdef01234567"]},
    {"before_seq": ["1"], "before_ts": ["1.0"], "before_hid": ["0123456789ABCDEF01234567"]},
    {"before_seq": ["1"], "before_ts": ["1.0"], "before_hid": ["0123456789abcdef0123456\n"]},
    {"before_seq": ["1"], "other": ["x"]},
])
def test_invalid_queries(query):
    assert endpoint.parse_history_query(query) is None


# --- the live source ------------------------------------------------------------------

def test_only_conversation_rows_come_back_oldest_first(chat_dir):
    write_live(chat_dir, [
        event(1, "notice", body=None, meta={"lock": "unlocked"}),
        event(2, "user_msg", body="hello"),
        event(3, "ack", body=None, meta={"client_msg_ids": ["a"]}),
        event(4, "turn_start", body=None),
        event(5, "status", body=None, meta={"lines": ["x"]}),
        event(6, "bubble_final", body="reply"),
        event(7, "notice", body=None, meta={"undelivered": "msg_00000001"}),
        event(8, "notice", body=None, meta={"transcript": {"client_msg_id": "msg_00000001", "text": "t"}}),
        event(9, "notice", body="a notice"),
        event(10, "notice", body=""),
        event(11, "delivery", body="card"),
        event(12, "media", body=None, meta={"media_id": "0" * 24}),
        event(13, "turn_end", body=None),
        event(14, "user_msg", body="newer"),
    ])
    result = page(chat_dir, before_seq=14)
    assert [item["seq"] for item in result["items"]] == [2, 6, 8, 9, 11, 12]
    assert result["has_more"] is False
    assert result["next"] == {"before_seq": 2, "before_ts": None, "before_hid": None}
    assert result["items"][0] == event(2, "user_msg", body="hello")


def test_limit_and_cursor(chat_dir):
    write_live(chat_dir, [event(seq) for seq in range(1, 21)])
    result = page(chat_dir, before_seq=21, limit=5)
    assert [item["seq"] for item in result["items"]] == [16, 17, 18, 19, 20]
    assert result["has_more"] is True and result["next"]["before_seq"] == 16


def test_before_seq_zero_returns_nothing_live(chat_dir):
    write_live(chat_dir, [event(1)])
    result = page(chat_dir, before_seq=0)
    assert result["items"] == [] and result["has_more"] is False


def test_archives_join_dedupe_and_order(chat_dir):
    lock = event(1, "notice", body="locked", meta={"lock": "locked"})
    write_archive(chat_dir, [lock] + [event(seq) for seq in range(2, 11)])
    # The next archive starts with the kept lock event (out of place), then its kept suffix.
    write_archive(chat_dir, [lock] + [event(seq) for seq in range(8, 21)])
    write_live(chat_dir, [lock] + [event(seq) for seq in range(18, 31)])
    collected = walk_all(chat_dir, 31, limit=4)
    assert [item["seq"] for item in collected] == list(range(1, 31))


def test_foreign_archive_names_and_symlinks_are_ignored(chat_dir, tmp_path):
    write_live(chat_dir, [event(10)])
    write_archive(chat_dir, [event(5)], name="events-old-seq5.jsonl")
    write_archive(chat_dir, [event(6)], name="events-20260101-000000-seq6.jsonl.bak")
    outside = tmp_path / "outside.jsonl"
    write_jsonl(outside, [event(7)])
    os.symlink(outside, chat_dir / "archive" / "events-20260101-000000-seq7.jsonl")
    assert [item["seq"] for item in page(chat_dir, before_seq=11)["items"]] == [10]


def test_unsafe_archive_dir_is_ignored(chat_dir):
    write_live(chat_dir, [event(10)])
    write_archive(chat_dir, [event(5)])
    os.chmod(chat_dir / "archive", 0o755)
    assert [item["seq"] for item in page(chat_dir, before_seq=11)["items"]] == [10]


def test_random_logs_page_completely(chat_dir):
    rng = random.Random(7)
    all_events, seq = [], 0
    for _ in range(300):
        seq += rng.randint(1, 3)
        kind = rng.choice(["user_msg", "bubble_final", "status", "ack", "notice"])
        all_events.append(event(seq, kind, body="b%d" % seq if kind != "ack" else None))
    third = len(all_events) // 3
    write_archive(chat_dir, all_events[: third + 20])
    write_archive(chat_dir, all_events[third: 2 * third + 10])
    write_live(chat_dir, all_events[2 * third:])
    entries = [imported(rng.uniform(0, seq), body="imp%d" % index) for index in range(80)]
    write_imported(chat_dir, entries)
    for limit in (1, 7, 100):
        collected = walk_all(chat_dir, seq + 1, limit)
        live_seqs = [item["seq"] for item in collected if "seq" in item]
        expected = [record["seq"] for record in all_events if record["type"] in ("user_msg", "bubble_final", "notice")]
        assert sorted(live_seqs) == expected and len(set(live_seqs)) == len(live_seqs)
        hids = [item["hid"] for item in collected if item.get("origin") == "import"]
        assert sorted(hids) == sorted(record["hid"] for record in entries)
        assert [item["ts"] for item in collected] == sorted(item["ts"] for item in collected)


# --- the imported source and the merge ------------------------------------------------

def test_imported_items_are_event_shaped(chat_dir):
    write_imported(chat_dir, [imported(5.0, role="assistant", body="reply...", excerpt=True),
                              imported(4.0, body="<img src=x onerror=alert(1)>", media_kind="photo")])
    items = page(chat_dir, before_seq=0)["items"]
    assert items[0] == {"type": "user_msg", "origin": "import", "ts": 4.0, "hid": items[0]["hid"],
                        "body": "<img src=x onerror=alert(1)>",
                        "meta": {"imported": True, "excerpt": False, "media_kind": "photo"}}
    assert items[1]["type"] == "bubble_final" and items[1]["meta"]["excerpt"] is True
    assert "seq" not in items[0]


def test_merge_by_ts_with_ties_live_first(chat_dir):
    write_live(chat_dir, [event(1, ts=10.0), event(2, ts=30.0)])
    entries = [imported(20.0), imported(30.0, body="tie")]
    write_imported(chat_dir, entries)
    result = page(chat_dir, before_seq=3, limit=2)
    # Newest first: live 30 (tie, live first), then imported 30; returned oldest first.
    assert [(item.get("seq"), item["ts"]) for item in result["items"]] == [(None, 30.0), (2, 30.0)]
    assert result["next"]["before_seq"] == 2
    assert result["next"]["before_ts"] == 30.0 and result["next"]["before_hid"] == result["items"][0]["hid"]
    rest = page(chat_dir, **{"before_seq": 2, "before_ts": 30.0, "before_hid": result["items"][0]["hid"]})
    assert [item["ts"] for item in rest["items"]] == [10.0, 20.0] and rest["has_more"] is False


def test_response_is_capped_near_2_mib(chat_dir):
    big = "z" * (400 * 1024)
    write_live(chat_dir, [event(seq, body=big) for seq in range(1, 11)])
    result = page(chat_dir, before_seq=11, limit=100)
    assert 1 <= len(result["items"]) <= 5 and result["has_more"] is True
    assert len(json.dumps(result["items"])) <= endpoint.MAX_PAGE_BYTES


def test_a_line_over_the_event_cap_is_never_served(chat_dir):
    write_live(chat_dir, [event(1, body="q" * chat_event_log.MAX_EVENT_LINE_BYTES), event(2, body="small")])
    assert [item["seq"] for item in page(chat_dir, before_seq=3)["items"]] == [2]


def test_a_single_oversize_item_still_comes_back(chat_dir):
    write_live(chat_dir, [event(1, body="q" * (500 * 1024))])
    with mock.patch.object(endpoint, "MAX_PAGE_BYTES", 1024):
        result = page(chat_dir, before_seq=2)
    assert len(result["items"]) == 1 and result["has_more"] is False


# --- caching and cost bounds ----------------------------------------------------------

def test_archive_parse_is_cached(chat_dir):
    write_archive(chat_dir, [event(seq) for seq in range(1, 6)])
    write_live(chat_dir, [event(9)])
    reader = sources.HistorySourceReader()
    page(chat_dir, before_seq=9, reader=reader)
    with mock.patch.object(sources, "parse_log_file", side_effect=AssertionError("re-parsed")):
        assert len(page(chat_dir, before_seq=9, reader=reader)["items"]) == 5


def test_archive_cache_is_bounded(chat_dir):
    for index in range(5):
        write_archive(chat_dir, [event(index * 10 + offset, body="w" * 2000) for offset in range(1, 10)])
    write_live(chat_dir, [event(100)])
    reader = sources.HistorySourceReader()
    with mock.patch.object(sources, "ARCHIVE_CACHE_MAX_BYTES", 40000):
        walk = walk_all(chat_dir, 101, limit=100)
        page(chat_dir, before_seq=101, limit=100, reader=reader)
        assert reader.cached_archive_bytes() <= 40000
    assert len(walk) == 46


def test_cold_parse_budget_answers_busy_then_progresses(chat_dir):
    for index in range(6):
        write_archive(chat_dir, [event(index * 10 + offset, body="w" * 3000) for offset in range(1, 10)])
    write_live(chat_dir, [event(100)])
    reader = sources.HistorySourceReader()
    busy = 0
    with mock.patch.object(sources, "COLD_PARSE_BUDGET_BYTES", 30000):
        for _ in range(20):
            try:
                result = page(chat_dir, before_seq=8, limit=100, reader=reader)
                break
            except sources.HistoryBusy:
                busy += 1
        else:
            raise AssertionError("never made progress")
    assert busy >= 1
    assert [item["seq"] for item in result["items"]] == list(range(1, 8))


def test_oversize_live_log_is_skipped_and_archives_still_page(chat_dir):
    write_archive(chat_dir, [event(seq) for seq in range(1, 4)])
    write_live(chat_dir, [event(seq, body="w" * 100) for seq in range(4, 8)])
    with mock.patch.object(sources, "MAX_LOG_FILE_BYTES", 400):
        result = page(chat_dir, before_seq=8)
    assert [item["seq"] for item in result["items"]] == [1, 2, 3]


# --- audit r1 S1: unusable archives never block older pages --------------------------------

def test_an_unreadable_archive_between_good_ones_still_pages_through_both(chat_dir):
    write_archive(chat_dir, [event(seq) for seq in range(1, 6)])
    bad = write_archive(chat_dir, [event(seq) for seq in range(6, 11)])
    write_archive(chat_dir, [event(seq) for seq in range(11, 16)])
    write_live(chat_dir, [event(20)])
    os.chmod(bad, 0)
    try:
        collected = walk_all(chat_dir, 21, limit=3)
    finally:
        os.chmod(bad, 0o600)
    assert [item["seq"] for item in collected] == [1, 2, 3, 4, 5, 11, 12, 13, 14, 15, 20]


def test_an_oversize_archive_is_skipped_without_spending_the_budget(chat_dir, caplog):
    write_archive(chat_dir, [event(seq, body="a" * 3000) for seq in range(1, 6)])
    write_archive(chat_dir, [event(seq, body="b" * 3000) for seq in range(6, 11)])
    write_archive(chat_dir, [event(seq, body="c" * 9000) for seq in range(11, 16)])
    write_live(chat_dir, [event(20)])
    reader = sources.HistorySourceReader()
    with mock.patch.object(sources, "MAX_LOG_FILE_BYTES", 40000), \
            mock.patch.object(sources, "COLD_PARSE_BUDGET_BYTES", 40000), caplog.at_level("WARNING"):
        first = page(chat_dir, before_seq=8, limit=100, reader=reader)
        second = page(chat_dir, before_seq=8, limit=100, reader=reader)
    assert [item["seq"] for item in first["items"]] == [1, 2, 3, 4, 5, 6, 7]
    assert second["items"] == first["items"]
    warnings = [record.getMessage() for record in caplog.records if "unusable" in record.getMessage()]
    assert len(warnings) == 1 and "seq15" in warnings[0]


def test_an_unusable_archive_is_retried_once_it_changes(chat_dir):
    bad = write_archive(chat_dir, [event(seq) for seq in range(1, 4)])
    write_live(chat_dir, [event(9)])
    reader = sources.HistorySourceReader()
    os.chmod(bad, 0)
    try:
        assert [item["seq"] for item in page(chat_dir, before_seq=10, reader=reader)["items"]] == [9]
    finally:
        os.chmod(bad, 0o600)
    write_jsonl(bad, [event(seq) for seq in range(1, 5)])
    assert [item["seq"] for item in page(chat_dir, before_seq=10, reader=reader)["items"]] == [1, 2, 3, 4, 9]


def test_cold_budget_covers_many_normal_archives():
    # A normal archive is the whole live log at archiving time (~4 MiB); a cold request must
    # get through a long history without a 503 round per archive.
    assert sources.COLD_PARSE_BUDGET_BYTES >= 16 * chat_event_log.COMPACT_THRESHOLD_BYTES


# --- audit r1 n3: blank values are not "absent" ------------------------------------------

@pytest.mark.parametrize("query", [
    {"before_seq": ["5"], "limit": [""]},
    {"before_seq": ["5"], "before_ts": [""], "before_hid": [""]},
    {"before_seq": [""]},
])
def test_blank_values_are_400(query):
    assert endpoint.parse_history_query(query) is None


# --- HTTP ---------------------------------------------------------------------------

class ChatHistoryHttpTests(ChatHttpTestBase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(endpoint, "CHAT_DIR", self.chat_dir)
        patcher.start()
        self.addCleanup(patcher.stop)
        endpoint.HISTORY_LIMITER.reset()

    def test_returns_a_page(self):
        write_live(self.chat_dir, [event(1, body="<script>alert(1)</script>"), event(2)])
        status, headers, body = self.get("/api/chat/history?before_seq=3&limit=10")
        self.assertEqual(status, 200)
        self.assertIn("no-store", headers.get("Cache-Control", ""))
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        reply = json.loads(body)
        self.assertEqual([item["seq"] for item in reply["items"]], [1, 2])
        self.assertEqual(reply["items"][0]["body"], "<script>alert(1)</script>")

    def test_bad_params_are_400(self):
        for path in ("/api/chat/history?before_seq=5&limit=", "/api/chat/history?before_seq=5&before_ts=&before_hid=",
                     "/api/chat/history", "/api/chat/history?before_seq=x", "/api/chat/history?before_seq=1&limit=0",
                     "/api/chat/history?before_seq=1&before_seq=2", "/api/chat/history?before_seq=1&junk=1"):
            self.assertEqual(self.get(path)[0], 400, path)

    def test_locked_without_cookie(self):
        self.assertEqual(self.get("/api/chat/history?before_seq=1", cookie=False)[0], 401)

    def test_gate_off_is_unknown_route(self):
        import unlock_gate
        unlock_gate.GATE_ENABLED_CACHE = False
        status, headers, body = self.get("/api/chat/history?before_seq=1")
        self.assertEqual(status, 404)
        self.assertIn("no-store", headers.get("Cache-Control", ""))

    def test_cross_site_fetch_is_403(self):
        status, _, _ = self.get("/api/chat/history?before_seq=1", headers={"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)

    def test_rate_limited_after_60_a_minute(self):
        write_live(self.chat_dir, [event(1)])
        for _ in range(60):
            self.assertEqual(self.get("/api/chat/history?before_seq=2")[0], 200)
        status, headers, _ = self.get("/api/chat/history?before_seq=2")
        self.assertEqual(status, 429)
        self.assertIn("Retry-After", headers)

    def test_busy_is_503_with_retry_after(self):
        with mock.patch.object(sources.HistorySourceReader, "newest_live_before", side_effect=sources.HistoryBusy()):
            status, headers, _ = self.get("/api/chat/history?before_seq=2")
        self.assertEqual(status, 503)
        self.assertIn("Retry-After", headers)

    def test_logs_carry_no_text(self):
        write_live(self.chat_dir, [event(1, body="ZZHIST-private-words")])
        write_imported(self.chat_dir, [imported(0.5, body="ZZHIST-imported-words")])
        self.assertEqual(self.get("/api/chat/history?before_seq=2")[0], 200)
        self.assertFalse([line for line in self.log_lines if "ZZHIST" in line])

    def test_post_is_not_a_route(self):
        self.assertEqual(self.post("/api/chat/history?before_seq=1", {})[0], 404)


# --- audit r2 n8: unusable memory recovers without a restart -------------------------------

def test_a_chmod_repair_brings_an_archive_back_at_once(chat_dir):
    bad = write_archive(chat_dir, [event(seq) for seq in range(1, 4)])
    write_live(chat_dir, [event(9)])
    reader = sources.HistorySourceReader()
    os.chmod(bad, 0)
    try:
        assert [item["seq"] for item in page(chat_dir, before_seq=10, reader=reader)["items"]] == [9]
    finally:
        os.chmod(bad, 0o600)   # changes ctime only: same inode, size and mtime
    assert [item["seq"] for item in page(chat_dir, before_seq=10, reader=reader)["items"]] == [1, 2, 3, 9]


def test_a_transient_open_error_is_retried_after_the_expiry(chat_dir):
    write_archive(chat_dir, [event(seq) for seq in range(1, 4)])
    write_live(chat_dir, [event(9)])
    reader = sources.HistorySourceReader()
    real_open = os.open
    failures = {"left": 1}

    def flaky_open(path, *args, **kwargs):
        if "archive" in str(path) and failures["left"]:
            failures["left"] -= 1
            raise OSError(24, "Too many open files")
        return real_open(path, *args, **kwargs)

    clock = {"now": 1000.0}
    with mock.patch.object(sources.time, "monotonic", lambda: clock["now"]):
        with mock.patch.object(sources.os, "open", flaky_open):
            assert [item["seq"] for item in page(chat_dir, before_seq=10, reader=reader)["items"]] == [9]
        assert [item["seq"] for item in page(chat_dir, before_seq=10, reader=reader)["items"]] == [9]
        clock["now"] += sources.UNUSABLE_RETRY_SECONDS + 1
        assert [item["seq"] for item in page(chat_dir, before_seq=10, reader=reader)["items"]] == [1, 2, 3, 9]
