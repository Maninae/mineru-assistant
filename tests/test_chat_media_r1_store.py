#!/usr/bin/env python3
"""Media-store regressions for web chat Phase 3 audit round 1 (web app side): S1, S3, n1, n2, n3, n5.

Each test is named after its finding and uses the production data shape (files staged in
`media/.tmp/`, `finalize_upload` / `store_outbound_media` / `sweep_media`, spool files named
`<epoch_ms>-<client_msg_id>.json` in `inbound/`).

Run: python3 -m pytest tests/test_chat_media_r1_store.py -q
"""

import os
import struct
import subprocess
import sys
import time
import zlib
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

from lib import chat_media_convert, chat_media_probe, chat_media_store, chat_media_sweep  # noqa: E402
from lib.chat_media_sniff import sanitize_document_name  # noqa: E402
from test_chat_media_helpers import make_gif, make_jpeg_header, make_m4a, make_mp4, make_png, make_real_m4a  # noqa: E402

SIPS_AVAILABLE = os.path.exists("/usr/bin/sips")
HOUR = 3600


@pytest.fixture
def chat_dir(tmp_path):
    directory = tmp_path / "chat"
    directory.mkdir(mode=0o700)
    chat_media_store.ensure_media_dir(directory)
    return directory


def stage(chat_dir: Path, data: bytes) -> Path:
    path = chat_media_store.temp_dir_of(chat_dir) / ("%s.part" % os.urandom(6).hex())
    path.write_bytes(data)
    return path


def rejection_reason(chat_dir, data, kind="photo", hint=None, name=None) -> str:
    with pytest.raises(chat_media_store.MediaRejected) as rejected:
        chat_media_store.finalize_upload(chat_dir, stage(chat_dir, data), kind, name, hint)
    return rejected.value.reason


def png_header_only(width: int, height: int) -> bytes:
    """A PNG whose IHDR claims width x height, with one tiny IDAT (decoding it would allocate the canvas)."""
    def chunk(chunk_type: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" * 64)) + chunk(b"IEND", b""))


def sips_conversions(recorder):
    return [argv for argv in recorder if "format" in argv]


# --- S1: pixel-dimension cap before any decode ---------------------------------------

def test_r1_s1_png_and_gif_over_the_pixel_cap_refused_before_sips(chat_dir):
    calls = []

    def fake_run(argv, **_kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 1)
    with mock.patch.object(chat_media_convert.subprocess, "run", fake_run):
        for data in (png_header_only(20000, 20000), png_header_only(16385, 100), png_header_only(9000, 9000),
                     make_gif(20000, 20000)):
            assert rejection_reason(chat_dir, data) == "too_large"
    assert sips_conversions(calls) == []   # sips never decoded anything


def test_r1_s1_heic_dimensions_come_from_the_header_probe(chat_dir):
    heic = struct.pack(">I", 24) + b"ftypheic" + b"\x00\x00\x00\x00" + b"mif1heic" + b"\x00" * 64
    calls = []
    with mock.patch.object(chat_media_probe, "run_subprocess",
                           return_value=subprocess.CompletedProcess([], 0, b"/x\n  pixelWidth: 20000\n  pixelHeight: 20000\n")), \
            mock.patch.object(chat_media_convert.subprocess, "run", side_effect=lambda argv, **_k: calls.append(argv)):
        assert rejection_reason(chat_dir, heic) == "too_large"
    assert calls == []
    with mock.patch.object(chat_media_probe, "run_subprocess", return_value=subprocess.CompletedProcess([], 1, b"")):
        assert rejection_reason(chat_dir, heic) == "not_an_image"   # no dimensions at all: never decoded


def test_r1_s1_kept_jpeg_over_the_pixel_cap_refused(chat_dir):
    assert rejection_reason(chat_dir, make_jpeg_header(20000, 20000)) == "too_large"
    assert rejection_reason(chat_dir, make_jpeg_header(40000, 10)) == "too_large"


@pytest.mark.skipif(not SIPS_AVAILABLE, reason="no /usr/bin/sips")
def test_r1_s1_photo_over_4096_is_stored_resized_and_small_ones_are_not_upscaled(chat_dir, tmp_path):
    wide = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_png(5000, 40)), "photo", None, None)
    assert wide["width"] == 4096 and wide["height"] in (32, 33)   # 40 * 4096 / 5000, rounded by sips
    png_path, jpeg_path = tmp_path / "big.png", tmp_path / "big.jpg"
    png_path.write_bytes(make_png(4500, 30))
    subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", str(png_path), "--out", str(jpeg_path)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60, check=True)
    big_jpeg = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, jpeg_path.read_bytes()), "photo", None, None)
    assert big_jpeg["width"] == 4096 and big_jpeg["mime"] == "image/jpeg"
    small = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_png(40, 30)), "photo", None, None)
    assert (small["width"], small["height"]) == (40, 30)


def test_r1_s1_outbound_photo_over_the_cap_refused(chat_dir, tmp_path):
    source = tmp_path / "render.png"
    source.write_bytes(png_header_only(20000, 20000))
    with pytest.raises(chat_media_store.MediaRejected) as rejected:
        chat_media_store.store_outbound_media(chat_dir, source, None)
    assert rejected.value.reason == "too_large"


# --- n2: a kept JPEG is validated structurally, quickly ---------------------------------

@pytest.mark.parametrize("tail", [
    b"<html><script>alert(1)</script></html>",
    b"<svg xmlns='http://www.w3.org/2000/svg'><script>x</script></svg>",
    b"%PDF-1.7\n1 0 obj\n",
])
def test_r1_n2_jpeg_magic_followed_by_non_image_rejected(chat_dir, tail):
    assert rejection_reason(chat_dir, b"\xff\xd8\xff" + tail) == "not_an_image"


def test_r1_n2_jpeg_without_sof_or_with_zero_size_rejected(chat_dir):
    no_sof = b"\xff\xd8\xff\xe0\x00\x10" + b"JFIF\x00" + b"\x00" * 9 + b"\xff\xd9"
    zero = make_jpeg_header(0, 48)
    for data in (no_sof, zero):
        assert rejection_reason(chat_dir, data) == "not_an_image"


def test_r1_n2_fill_byte_run_is_cheap(chat_dir):
    data = b"\xff\xd8" + b"\xff" * (4 * 1024 * 1024 + 512 * 1024)
    started = time.monotonic()
    assert rejection_reason(chat_dir, data) == "not_an_image"
    assert time.monotonic() - started < 0.3   # measured 0.71 s in jpeg_dimensions before the fix


# --- n1: the voice cap is decided by the real audio --------------------------------------

def patch_mvhd_duration(data: bytes, seconds: int) -> bytes:
    offset = data.index(b"mvhd") + 4
    version = data[offset]
    if version == 1:
        timescale = struct.unpack(">I", data[offset + 20:offset + 24])[0]
        return data[:offset + 24] + struct.pack(">Q", seconds * timescale) + data[offset + 32:]
    timescale = struct.unpack(">I", data[offset + 12:offset + 16])[0]
    return data[:offset + 16] + struct.pack(">I", seconds * timescale) + data[offset + 20:]


def test_r1_n1_patched_mvhd_cannot_shorten_a_long_recording(chat_dir):
    patched = patch_mvhd_duration(make_real_m4a(200.0), 5)
    assert rejection_reason(chat_dir, patched, "voice", 5.0) == "too_long"


def test_r1_n1_junk_appended_cannot_bypass_the_box_tree(chat_dir):
    assert rejection_reason(chat_dir, make_real_m4a(200.0) + b"junk", "voice", 5.0) == "not_mp4_audio"
    assert rejection_reason(chat_dir, make_mp4(2.0) + b"junk", "voice", 2.0) == "not_mp4_audio"


def test_r1_n1_voice_cap_is_180_seconds(chat_dir):
    assert rejection_reason(chat_dir, make_real_m4a(182.0), "voice") == "too_long"
    kept = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_real_m4a(170.0)), "voice", None, 170.0)
    assert 169.0 < kept["duration_s"] < 181.0


def test_r1_n1_a_sound_track_without_samples_has_no_duration(chat_dir):
    assert rejection_reason(chat_dir, make_m4a(0.0), "voice", 3.0) == "no_duration"


# --- n3: document names ------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("\u53d1\u7968.txt", "document.txt"),
    ("\u00e9.txt", "document.txt"),
    ("--version.txt", "version.txt"),
    ("-rf .txt", "rf.txt"),
    (" - .md", "document.md"),
    ("\u6c6a notes 2026.txt", "notes 2026.txt"),
    ("evil.exe", None),
])
def test_r1_n3_names_fall_back_and_never_start_with_a_dash(raw, expected):
    assert sanitize_document_name(raw) == expected


def test_r1_n3_all_non_ascii_document_is_stored(chat_dir):
    sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, b"hello"), "document", "\u53d1\u7968.txt", None)
    assert sidecar["name"] == "document.txt"


# --- n5: content is durable before its sidecar --------------------------------------------

def test_r1_n5_content_and_dir_fsynced_before_the_sidecar(chat_dir):
    order = []
    real_fsync_path, real_write_sidecar = chat_media_store.fsync_path, chat_media_store.write_sidecar

    def recording_fsync(path):
        order.append(("fsync", Path(path).name))
        return real_fsync_path(path)

    def recording_write_sidecar(chat, record):
        order.append(("sidecar", record["media_id"]))
        return real_write_sidecar(chat, record)
    with mock.patch.object(chat_media_store, "fsync_path", recording_fsync), \
            mock.patch.object(chat_media_store, "write_sidecar", recording_write_sidecar):
        chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_jpeg_header()), "photo", None, None)
    kinds = [kind for kind, _ in order]
    assert kinds == ["fsync", "fsync", "sidecar"]
    assert order[1][1] == "media"


# --- S3: retention never loses an undelivered message --------------------------------------

def sent_item(chat_dir, client_msg_id, created_hours_ago, sidecar_written_hours_ago):
    sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_jpeg_header()), "photo", None, None)
    chat_media_store.mark_sent(chat_dir, sidecar["media_id"], client_msg_id)
    record = dict(chat_media_store.read_sidecar(chat_dir, sidecar["media_id"]), created=time.time() - created_hours_ago * HOUR)
    chat_media_store.write_sidecar(chat_dir, record)
    then = time.time() - sidecar_written_hours_ago * HOUR
    os.utime(str(chat_media_store.sidecar_path(chat_dir, sidecar["media_id"])), (then, then))
    return record


def pending_item(chat_dir, created_minutes_ago):
    sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_jpeg_header()), "photo", None, None)
    record = dict(sidecar, created=time.time() - created_minutes_ago * 60)
    return chat_media_store.write_sidecar(chat_dir, record)


def spool(chat_dir, client_msg_id):
    inbound = chat_dir / "inbound"
    inbound.mkdir(mode=0o700, exist_ok=True)
    (inbound / ("%d-%s.json" % (int(time.time() * 1000), client_msg_id))).write_text("{}")


def alive(chat_dir, record) -> bool:
    return chat_media_store.read_sidecar(chat_dir, record["media_id"]) is not None


def sweep_with_budget(chat_dir, items_allowed):
    size = len(make_jpeg_header())
    with mock.patch.object(chat_media_sweep, "STORE_BUDGET_BYTES", size * items_allowed):
        return chat_media_store.sweep_media(chat_dir, time.time())


def test_r1_s3_item_whose_spool_file_waits_is_never_evicted(chat_dir):
    waiting = sent_item(chat_dir, "holiday_0001", 3, 3)
    spool(chat_dir, "holiday_0001")
    fetched = sent_item(chat_dir, "older_00001", 4, 4)
    counts = sweep_with_budget(chat_dir, 0)
    assert alive(chat_dir, waiting) and not alive(chat_dir, fetched)
    assert counts["over_budget"] == 1


def test_r1_s3_recently_sent_item_is_never_evicted(chat_dir):
    just_sent = sent_item(chat_dir, "late_send_01", 1.9, 0.01)   # uploaded long ago, marked sent just now
    sweep_with_budget(chat_dir, 0)
    assert alive(chat_dir, just_sent)


def test_r1_s3_unreadable_inbound_protects_every_sent_item(chat_dir):
    item = sent_item(chat_dir, "message_0001", 3, 3)
    inbound = chat_dir / "inbound"
    inbound.mkdir(mode=0o700)
    os.chmod(str(inbound), 0)
    try:
        sweep_with_budget(chat_dir, 0)
    finally:
        os.chmod(str(inbound), 0o700)
    assert alive(chat_dir, item)


def test_r1_s3_abandoned_pending_uploads_never_cost_history(chat_dir):
    """Restated for audit r2 n8: pending bytes count only against the pending ceiling, never the history budget."""
    size = len(make_jpeg_header())
    history = sent_item(chat_dir, "message_0001", 5, 5)
    abandoned = [pending_item(chat_dir, 30) for _ in range(3)]
    fresh = pending_item(chat_dir, 1)
    with mock.patch.object(chat_media_sweep, "PENDING_BUDGET_BYTES", 2 * size):
        counts = sweep_with_budget(chat_dir, 1)   # history exactly at its budget, 4 pending with room for 2
    assert alive(chat_dir, history) and alive(chat_dir, fresh)
    assert sum(alive(chat_dir, record) for record in abandoned) == 1   # oldest first, the fresh one in grace
    assert counts["over_budget"] == 2


def test_r1_s3_pending_ceiling_is_its_own_budget(chat_dir):
    size = len(make_jpeg_header())
    pending = [pending_item(chat_dir, 30) for _ in range(3)]
    assert chat_media_store.pending_upload_bytes(chat_dir, time.time()) == 3 * size
    with mock.patch.object(chat_media_sweep, "PENDING_BUDGET_BYTES", size):
        sweep_with_budget(chat_dir, 100)
    assert sum(alive(chat_dir, record) for record in pending) == 1


def test_r1_s3_pending_removal_rechecks_the_state_under_the_lock(chat_dir):
    item = pending_item(chat_dir, 3 * 60)
    chat_media_store.mark_sent(chat_dir, item["media_id"], "message_0009")   # a send won the race
    assert chat_media_sweep.remove_if_still_pending(chat_dir, item["media_id"]) is False
    assert alive(chat_dir, item)
