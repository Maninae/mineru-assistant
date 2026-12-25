#!/usr/bin/env python3
"""Media-store regressions for web chat Phase 3 audit round 2 (web app side): n2, n8, n9, n10.

- n2: no byte pattern makes the JPEG structure walk cost more than its marker bound.
- n8: never-sent uploads inside their grace never push delivered history out.
- n9: at the pending ceiling, stale never-sent uploads are reclaimed to make room.
- n10: a waiting spool file protects media for 24 h at most, and the whole store has an
  upload-time hard ceiling.

Run: python3 -m pytest tests/test_chat_media_r2_store.py -q
"""

import os
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

from lib import chat_media_admission, chat_media_jpeg, chat_media_store, chat_media_sweep  # noqa: E402
from test_chat_media_helpers import make_jpeg_header  # noqa: E402
from test_chat_media_r1_store import alive, pending_item, sent_item, spool  # noqa: E402

HOUR = 3600
FOUR_MIB = 4 * 1024 * 1024
SOF = b"\xff\xc0\x00\x0b\x08\x00\x08\x00\x10\x01\x01\x11\x00"


@pytest.fixture
def chat_dir(tmp_path):
    directory = tmp_path / "chat"
    directory.mkdir(mode=0o700)
    chat_media_store.ensure_media_dir(directory)
    return directory


ITEM_SIZE = len(make_jpeg_header())


def sweep(chat_dir, sent_items_allowed, pending_items_allowed=1000, now=None):
    with mock.patch.object(chat_media_sweep, "STORE_BUDGET_BYTES", ITEM_SIZE * sent_items_allowed), \
            mock.patch.object(chat_media_sweep, "PENDING_BUDGET_BYTES", ITEM_SIZE * pending_items_allowed):
        return chat_media_store.sweep_media(chat_dir, now or time.time())


# --- n2 ------------------------------------------------------------------------------------

@pytest.mark.parametrize("label,data", [
    ("RST0 flood", b"\xff\xd8" + b"\xff\xd0" * (FOUR_MIB // 2)),
    ("TEM flood", b"\xff\xd8" + b"\xff\x01" * (FOUR_MIB // 2)),
    ("junk byte + RST", b"\xff\xd8" + b"x\xff\xd0" * (FOUR_MIB // 3)),
    ("1023 segments then RST", b"\xff\xd8" + b"\xff\xe0\x00\x02" * 1023 + b"\xff\xd0" * (FOUR_MIB // 2)),
    ("SOF then RST, never SOS", b"\xff\xd8" + SOF + b"\xff\xd0" * (FOUR_MIB // 2)),
])
def test_r2_n2_standalone_marker_floods_are_cheap(label, data):
    started = time.monotonic()
    assert chat_media_jpeg.walk_jpeg_segments(data[:FOUR_MIB]) is None, label
    assert time.monotonic() - started < 0.05, label   # measured 0.47-0.57 s before the fix


def test_r2_n2_real_shaped_jpegs_still_pass():
    assert chat_media_jpeg.walk_jpeg_segments(make_jpeg_header(64, 48)) == (64, 48)
    with_restart_interval = b"\xff\xd8\xff\xdd\x00\x04\x00\x10" + SOF + b"\xff\xda\x00\x02"
    assert chat_media_jpeg.walk_jpeg_segments(with_restart_interval) == (16, 8)


# --- n8 ------------------------------------------------------------------------------------

def test_r2_n8_fresh_pending_uploads_never_evict_history(chat_dir):
    history = [sent_item(chat_dir, "message_000%d" % index, 3, 3) for index in range(4)]
    fresh_pending = [pending_item(chat_dir, 1) for _ in range(4)]
    counts = sweep(chat_dir, sent_items_allowed=4)   # history exactly at its budget, pending on top
    assert counts["over_budget"] == 0
    assert all(alive(chat_dir, record) for record in history + fresh_pending)


def test_r2_n8_history_over_its_own_budget_is_still_trimmed(chat_dir):
    oldest = sent_item(chat_dir, "message_0001", 5, 5)
    newer = sent_item(chat_dir, "message_0002", 3, 3)
    pending_item(chat_dir, 1)
    counts = sweep(chat_dir, sent_items_allowed=1)
    assert counts["over_budget"] == 1 and not alive(chat_dir, oldest) and alive(chat_dir, newer)


# --- n9 ------------------------------------------------------------------------------------

def admit(chat_dir, incoming, pending_items_allowed, store_items_allowed=1000):
    return chat_media_admission.admit_upload(chat_dir, incoming, time.time(), ITEM_SIZE * pending_items_allowed,
                                             ITEM_SIZE * store_items_allowed)


def test_r2_n9_stale_pending_uploads_are_reclaimed_to_make_room(chat_dir):
    stale = [pending_item(chat_dir, minutes) for minutes in (50, 40, 30)]
    in_grace = pending_item(chat_dir, 2)
    assert admit(chat_dir, ITEM_SIZE, pending_items_allowed=4) is None
    assert not alive(chat_dir, stale[0])                       # the oldest went, and only it
    assert alive(chat_dir, stale[1]) and alive(chat_dir, stale[2]) and alive(chat_dir, in_grace)


def test_r2_n9_uploads_inside_their_grace_are_never_reclaimed(chat_dir):
    fresh = [pending_item(chat_dir, 1) for _ in range(3)]
    assert admit(chat_dir, ITEM_SIZE, pending_items_allowed=3) == "pending_full"
    assert all(alive(chat_dir, record) for record in fresh)


def test_r2_n9_a_send_racing_the_reclaim_wins(chat_dir):
    stale = pending_item(chat_dir, 50)
    chat_media_store.mark_sent(chat_dir, stale["media_id"], "message_0042")
    assert admit(chat_dir, ITEM_SIZE, pending_items_allowed=1) is None   # it is sent now: not pending at all
    assert alive(chat_dir, stale)


# --- n10 -----------------------------------------------------------------------------------

def test_r2_n10_protection_by_a_waiting_spool_file_lapses_after_24_hours(chat_dir):
    waiting_long = sent_item(chat_dir, "stuck_00001", 30, 25)
    spool(chat_dir, "stuck_00001")
    waiting_recent = sent_item(chat_dir, "recent_0001", 30, 2)
    spool(chat_dir, "recent_0001")
    counts = sweep(chat_dir, sent_items_allowed=0)
    assert counts["protection_lapsed"] == 1 and counts["over_budget"] == 1
    assert not alive(chat_dir, waiting_long) and alive(chat_dir, waiting_recent)


def test_r2_n10_the_whole_store_has_an_upload_time_ceiling(chat_dir):
    for index in range(3):
        sent_item(chat_dir, "message_000%d" % index, 2, 2)
        spool(chat_dir, "message_000%d" % index)   # all protected: the sweep may not touch them
    assert admit(chat_dir, ITEM_SIZE, pending_items_allowed=100, store_items_allowed=3) == "store_full"
    assert admit(chat_dir, ITEM_SIZE, pending_items_allowed=100, store_items_allowed=4) is None


def test_r2_n10_hard_ceiling_is_8_gib_and_above_both_budgets():
    assert chat_media_store.STORE_HARD_CEILING_BYTES == 8 * 1024 ** 3
    assert chat_media_store.STORE_HARD_CEILING_BYTES > chat_media_sweep.STORE_BUDGET_BYTES + chat_media_sweep.PENDING_BUDGET_BYTES


def test_r2_n10_a_missing_store_has_room_and_an_unlistable_one_fails_closed(tmp_path):
    chat = tmp_path / "chat"
    chat.mkdir(mode=0o700)
    assert admit(chat, ITEM_SIZE, pending_items_allowed=10) is None
    chat_media_store.ensure_media_dir(chat)
    os.chmod(str(chat / "media"), 0)
    try:
        assert admit(chat, ITEM_SIZE, pending_items_allowed=10) == "store_full"
    finally:
        os.chmod(str(chat / "media"), 0o700)
