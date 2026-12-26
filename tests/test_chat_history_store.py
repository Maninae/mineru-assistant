#!/usr/bin/env python3
"""The imported-history store (`lib/chat_history_store.py`): validation, caps, atomic writes, the cache.

Every fixture here is synthetic.

Run: python3 -m pytest tests/test_chat_history_store.py -q
"""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

from lib import chat_history_store as store  # noqa: E402


@pytest.fixture
def chat_dir(tmp_path):
    directory = tmp_path / "chat"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    return directory


def entry(ts, body="synthetic words", role="owner", **overrides):
    record = {"v": 1, "hid": store.make_hid("2026-01-02", "10:00", int(ts * 1000) % 1000, role, body + str(ts)),
              "ts": float(ts), "role": role, "body": body, "excerpt": False, "media_kind": None,
              "source_date": "2026-01-02"}
    record.update(overrides)
    return record


def write(chat_dir, entries):
    store.ensure_history_dir(chat_dir)
    with store.history_write_lock(chat_dir):
        return store.write_imported(chat_dir, entries)


def test_hid_is_24_hex_and_stable():
    first = store.make_hid("2026-01-02", "09:15", 0, "owner", "hello")
    assert first == store.make_hid("2026-01-02", "09:15", 0, "owner", "hello")
    assert len(first) == 24 and all(character in "0123456789abcdef" for character in first)
    assert first != store.make_hid("2026-01-02", "09:15", 1, "owner", "hello")


def test_round_trip_sorted_and_private(chat_dir):
    entries = [entry(300.0), entry(100.0), entry(200.0, role="assistant", excerpt=True, body="reply...")]
    write(chat_dir, entries)
    path = store.imported_path(chat_dir)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    read_back = store.read_imported(chat_dir)
    assert [item["ts"] for item in read_back] == [100.0, 200.0, 300.0]
    assert read_back[1]["excerpt"] is True
    assert not (path.parent / store.IMPORTED_TEMP_FILENAME).exists()


@pytest.mark.parametrize("change", [
    {"v": 2}, {"hid": "XYZ"}, {"hid": "a" * 23}, {"ts": float("nan")}, {"ts": True}, {"ts": -1.0},
    {"role": "system"}, {"body": None}, {"body": 7}, {"excerpt": "no"}, {"media_kind": "sticker"},
    {"source_date": "2026-13-01"}, {"source_date": "26-01-01"}, {"extra": 1},
])
def test_invalid_entries_are_rejected(change):
    assert store.validate_entry(dict(entry(1.0), **change)) is None


def test_missing_key_is_rejected():
    record = entry(1.0)
    del record["excerpt"]
    assert store.validate_entry(record) is None


def test_body_over_64_kib_is_rejected():
    assert store.validate_entry(entry(1.0, body="x" * (64 * 1024 + 1))) is None
    assert store.validate_entry(entry(1.0, body="x" * (64 * 1024))) is not None


def test_reader_drops_invalid_lines_and_duplicates(chat_dir):
    write(chat_dir, [entry(1.0), entry(2.0)])
    path = store.imported_path(chat_dir)
    good = path.read_bytes()
    first_line = good.split(b"\n")[0] + b"\n"
    path.write_bytes(good + b"not json\n" + json.dumps({"v": 1}).encode() + b"\n" + first_line + b"[1]\n")
    assert [item["ts"] for item in store.read_imported(chat_dir)] == [1.0, 2.0]


def test_reader_fails_closed_on_unsafe_paths(chat_dir, tmp_path):
    write(chat_dir, [entry(1.0)])
    history_dir = store.history_dir_of(chat_dir)
    os.chmod(history_dir, 0o755)
    assert store.read_imported(chat_dir) == []
    os.chmod(history_dir, 0o700)
    path = store.imported_path(chat_dir)
    real = tmp_path / "elsewhere.jsonl"
    os.replace(path, real)
    os.symlink(real, path)
    assert store.read_imported(chat_dir) == []


def test_missing_store_reads_empty(chat_dir):
    assert store.read_imported(chat_dir) == []


def test_writer_refuses_over_the_entry_cap(chat_dir, monkeypatch):
    monkeypatch.setattr(store, "MAX_IMPORTED_ENTRIES", 2)
    with pytest.raises(ValueError):
        write(chat_dir, [entry(1.0), entry(2.0), entry(3.0)])
    assert not store.imported_path(chat_dir).exists()


def test_writer_refuses_over_the_byte_cap(chat_dir, monkeypatch):
    monkeypatch.setattr(store, "MAX_IMPORTED_FILE_BYTES", 300)
    with pytest.raises(ValueError):
        write(chat_dir, [entry(1.0, body="y" * 400)])


def test_writer_refuses_invalid_entries(chat_dir):
    with pytest.raises(ValueError):
        write(chat_dir, [dict(entry(1.0), role="nobody")])


def test_writer_replaces_a_stale_temp_file(chat_dir):
    store.ensure_history_dir(chat_dir)
    stale = store.history_dir_of(chat_dir) / store.IMPORTED_TEMP_FILENAME
    stale.write_bytes(b"partial")
    write(chat_dir, [entry(1.0)])
    assert len(store.read_imported(chat_dir)) == 1


def test_remove_moves_the_store_aside(chat_dir):
    write(chat_dir, [entry(1.0)])
    with store.history_write_lock(chat_dir):
        moved = store.remove_imported(chat_dir)
    assert moved is not None and moved.name.startswith("removed-") and moved.exists()
    assert store.read_imported(chat_dir) == []
    with store.history_write_lock(chat_dir):
        assert store.remove_imported(chat_dir) is None


def test_cache_reuses_until_the_file_changes(chat_dir):
    cache = store.ImportedHistoryCache()
    write(chat_dir, [entry(1.0)])
    first = cache.get(chat_dir)
    assert cache.get(chat_dir) is first
    write(chat_dir, [entry(1.0), entry(2.0)])
    second = cache.get(chat_dir)
    assert second is not first and len(second.rows) == 2


def test_cache_older_than_cursor(chat_dir):
    cache = store.ImportedHistoryCache()
    entries = [entry(float(index)) for index in range(1, 11)]
    write(chat_dir, entries)
    snapshot = cache.get(chat_dir)
    sorted_entries = sorted(entries, key=lambda item: (item["ts"], item["hid"]))
    cursor = sorted_entries[5]
    older = snapshot.newest_before(cursor["ts"], cursor["hid"], 3)
    assert [row["ts"] for row in older] == [5.0, 4.0, 3.0]
    assert [row["ts"] for row in snapshot.newest_before(None, None, 2)] == [10.0, 9.0]
    assert snapshot.newest_before(1.0, sorted_entries[0]["hid"], 5) == []
