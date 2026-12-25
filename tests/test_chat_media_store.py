#!/usr/bin/env python3
"""Tests for the web chat media store (`lib/chat_media_store.py` and its helpers), Phase 3 section 1/7.

Covers sniffing from bytes (wrong magic, polyglots), ISO-BMFF walking (truncated, looping,
huge and zero-size boxes, fragmented durations, video-in-voice), documents and name
sanitizing, sidecar validation (symlinks, foreign-looking files, bad fields, id regex with a
trailing newline), finalize + mark_sent, outbound media, sips (mocked failure/timeout and
a real PNG and HEIC conversion), and the retention sweep.

Run: python3 -m pytest tests/test_chat_media_store.py -q
"""

import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

from lib import (  # noqa: E402
    chat_event_log, chat_media_convert, chat_media_isobmff, chat_media_store, chat_media_sweep, chat_media_voice,
)
from lib.chat_media_sniff import sanitize_document_name  # noqa: E402
from test_chat_media_helpers import (  # noqa: E402
    box, ftyp, make_gif, make_jpeg_header, make_m4a, make_mp4, make_png, make_real_m4a, make_webp_vp8x, mvhd, trak,
)

SIPS_AVAILABLE = os.path.exists("/usr/bin/sips")


@pytest.fixture
def chat_dir(tmp_path):
    directory = tmp_path / "chat"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    chat_media_store.ensure_media_dir(directory)
    return directory


def stage(chat_dir: Path, data: bytes) -> Path:
    path = chat_media_store.temp_dir_of(chat_dir) / ("%s.part" % os.urandom(6).hex())
    path.write_bytes(data)
    return path


def store_files(chat_dir: Path):
    return sorted(entry.name for entry in chat_media_store.media_dir_of(chat_dir).iterdir() if entry.name != ".tmp")


# --- layout ---------------------------------------------------------------------

def test_media_dirs_are_private(chat_dir):
    for path in (chat_media_store.media_dir_of(chat_dir), chat_media_store.temp_dir_of(chat_dir)):
        assert os.stat(path).st_mode & 0o777 == 0o700


def test_media_dir_symlink_refused(tmp_path):
    chat = tmp_path / "chat"
    chat.mkdir(mode=0o700)
    os.chmod(chat, 0o700)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    os.symlink(str(elsewhere), str(chat / "media"))
    with pytest.raises(PermissionError):
        chat_media_store.ensure_media_dir(chat)


def test_media_dir_loose_mode_refused(tmp_path):
    chat = tmp_path / "chat"
    chat.mkdir(mode=0o700)
    os.chmod(chat, 0o700)
    (chat / "media").mkdir()
    os.chmod(chat / "media", 0o755)
    with pytest.raises(PermissionError):
        chat_media_store.ensure_media_dir(chat)


# --- photos ---------------------------------------------------------------------

def test_jpeg_kept_as_is_with_dimensions(chat_dir):
    data = make_jpeg_header(321, 123)
    sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, data), "photo", None, None)
    assert (sidecar["kind"], sidecar["mime"], sidecar["ext"]) == ("photo", "image/jpeg", ".jpg")
    assert (sidecar["width"], sidecar["height"], sidecar["state"], sidecar["origin"]) == (321, 123, "pending", "upload")
    assert chat_media_store.content_path(chat_dir, sidecar).read_bytes() == data
    assert sidecar == chat_media_store.read_sidecar(chat_dir, sidecar["media_id"])
    assert list(chat_media_store.temp_dir_of(chat_dir).iterdir()) == []
    for name in store_files(chat_dir):
        assert os.stat(chat_media_store.media_dir_of(chat_dir) / name).st_mode & 0o777 == 0o600


@pytest.mark.parametrize("data,reason", [
    (b"%PDF-1.7 not an image", "not_an_image"),
    (b"<html><script>alert(1)</script>", "not_an_image"),
    (make_m4a(), "not_an_image"),          # ISO-BMFF but not a HEIF brand
    (b"", "empty"),
])
def test_photo_wrong_magic_rejected(chat_dir, data, reason):
    path = stage(chat_dir, data)
    with pytest.raises(chat_media_store.MediaRejected) as rejected:
        chat_media_store.finalize_upload(chat_dir, path, "photo", None, None)
    assert rejected.value.reason == reason
    assert store_files(chat_dir) == [] and not path.exists()


def test_photo_jpeg_over_final_cap_rejected(chat_dir):
    path = stage(chat_dir, make_jpeg_header() + b"\x00" * (chat_media_store.PHOTO_FINAL_MAX_BYTES + 1))
    with pytest.raises(chat_media_store.MediaRejected) as rejected:
        chat_media_store.finalize_upload(chat_dir, path, "photo", None, None)
    assert rejected.value.reason == "too_large"


def test_sips_failure_and_timeout_reject_cleanly(chat_dir):
    for side_effect, reason in ((None, "convert_failed"),
                                (subprocess.TimeoutExpired("sips", 30), "convert_timeout"),
                                (FileNotFoundError(), "convert_unavailable")):
        fake = mock.Mock(return_value=subprocess.CompletedProcess([], 1), side_effect=side_effect)
        with mock.patch.object(chat_media_convert.subprocess, "run", fake):
            with pytest.raises(chat_media_store.MediaRejected) as rejected:
                chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_png()), "photo", None, None)
        assert rejected.value.reason == reason
        argv = fake.call_args[0][0]
        assert argv[:7] == ["/usr/bin/sips", "-s", "format", "jpeg", "-s", "formatOptions", "85"]
        assert fake.call_args[1]["timeout"] == 30
    assert store_files(chat_dir) == [] and list(chat_media_store.temp_dir_of(chat_dir).iterdir()) == []


def test_sips_output_that_is_not_jpeg_rejected(chat_dir):
    def fake_run(argv, **_kwargs):
        Path(argv[-1]).write_bytes(make_png())
        return subprocess.CompletedProcess(argv, 0)
    with mock.patch.object(chat_media_convert.subprocess, "run", fake_run):
        with pytest.raises(chat_media_store.MediaRejected) as rejected:
            chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_gif()), "photo", None, None)
    assert rejected.value.reason == "convert_failed"
    assert list(chat_media_store.temp_dir_of(chat_dir).iterdir()) == []


def test_sips_runs_one_at_a_time(chat_dir):
    assert chat_media_convert.SIPS_LOCK.acquire(blocking=False)
    try:
        with mock.patch.object(chat_media_convert, "SIPS_LOCK_WAIT_SECONDS", 0.05):
            with pytest.raises(chat_media_store.MediaRejected) as rejected:
                chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_png()), "photo", None, None)
        assert rejected.value.reason == "convert_busy"
    finally:
        chat_media_convert.SIPS_LOCK.release()


@pytest.mark.skipif(not SIPS_AVAILABLE, reason="no /usr/bin/sips")
def test_real_sips_png_to_jpeg(chat_dir):
    sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_png(40, 30)), "photo", None, None)
    content = chat_media_store.content_path(chat_dir, sidecar).read_bytes()
    assert content[:3] == b"\xff\xd8\xff" and sidecar["mime"] == "image/jpeg"
    assert (sidecar["width"], sidecar["height"]) == (40, 30) and sidecar["size"] == len(content)


@pytest.mark.skipif(not SIPS_AVAILABLE, reason="no /usr/bin/sips")
def test_real_sips_heic_to_jpeg(chat_dir, tmp_path):
    png_path, heic_path = tmp_path / "in.png", tmp_path / "in.heic"
    png_path.write_bytes(make_png(48, 32))
    made = subprocess.run(["/usr/bin/sips", "-s", "format", "heic", str(png_path), "--out", str(heic_path)],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    if made.returncode != 0 or not heic_path.exists():
        pytest.skip("sips cannot write HEIC here")
    heic = heic_path.read_bytes()
    assert heic[4:8] == b"ftyp"
    sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, heic), "photo", None, None)
    assert chat_media_store.content_path(chat_dir, sidecar).read_bytes()[:3] == b"\xff\xd8\xff"
    assert (sidecar["width"], sidecar["height"]) == (48, 32)


# --- voice / ISO-BMFF -------------------------------------------------------------

def afinfo_says(seconds):
    """Stand in for afinfo on a synthetic (undecodable) M4A whose box tree is what the test is about."""
    return mock.patch.object(chat_media_voice, "probe_audio_duration", return_value=seconds)


def test_voice_duration_from_mvhd(chat_dir):
    with afinfo_says(4.4):
        sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_m4a(4.5)), "voice", None, 3.0)
    assert (sidecar["mime"], sidecar["ext"], sidecar["duration_s"]) == ("audio/mp4", ".m4a", 4.5)


def test_voice_duration_from_fragments(chat_dir):
    with afinfo_says(1.0):
        sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_m4a(6.0, fragmented=True)), "voice", None, None)
    assert abs(sidecar["duration_s"] - 6.0) < 0.05


def test_voice_real_file_duration_from_afinfo(chat_dir):
    sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_real_m4a(3.0)), "voice", None, None)
    assert abs(sidecar["duration_s"] - 3.0) < 0.2   # mvhd includes the AAC priming frames


def test_voice_with_video_track_rejected(chat_dir):
    with afinfo_says(3.0), pytest.raises(chat_media_store.MediaRejected) as rejected:
        chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_m4a(with_video=True)), "voice", None, 3.0)
    assert rejected.value.reason == "voice_has_video"


def test_voice_too_long_and_zero_rejected(chat_dir):
    for data, afinfo_seconds, hint, reason in ((make_m4a(181.0), 181.0, None, "too_long"),
                                               (make_m4a(0.0), None, 2.0, "no_duration"),
                                               (make_m4a(0.0), 3.0, 190.0, "too_long")):
        with afinfo_says(afinfo_seconds), pytest.raises(chat_media_store.MediaRejected) as rejected:
            chat_media_store.finalize_upload(chat_dir, stage(chat_dir, data), "voice", None, hint)
        assert rejected.value.reason == reason


def test_voice_cap_is_int_of_duration_at_most_180(chat_dir):
    with afinfo_says(180.999):
        sidecar = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_m4a(180.5)), "voice", None, None)
    assert sidecar["duration_s"] == 180.999
    with afinfo_says(181.0), pytest.raises(chat_media_store.MediaRejected) as rejected:
        chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_m4a(180.5)), "voice", None, None)
    assert rejected.value.reason == "too_long"


def test_voice_unwalkable_tree_is_rejected(chat_dir):
    broken = ftyp(b"M4A ") + b"\x00\x00\xff\xffmoov" + b"\x00" * 20   # moov claims more than the file
    unknown_brand = ftyp(b"zzzz", [b"zzzz"]) + b"\x00\x00\xff\xffmoov"
    for data in (broken, unknown_brand):
        with afinfo_says(2.5), pytest.raises(chat_media_store.MediaRejected) as rejected:
            chat_media_store.finalize_upload(chat_dir, stage(chat_dir, data), "voice", None, 2.5)
        assert rejected.value.reason == "not_mp4_audio"


def test_voice_not_isobmff_rejected(chat_dir):
    for data in (make_png(), b"\x00\x00\x00\x20ftzp" + b"\x00" * 40, b"OggS" + b"\x00" * 60):
        with pytest.raises(chat_media_store.MediaRejected):
            chat_media_store.finalize_upload(chat_dir, stage(chat_dir, data), "voice", None, 2.0)


@pytest.mark.parametrize("tail", [
    b"\x00\x00\x00\x04moov",                              # size below the header
    b"\x00\x00\x00\x01moov" + b"\x00" * 4,                # largesize cut short
    b"\x00\x00\x00\x01moov" + b"\xff" * 8,                # 64-bit size far past the file
    b"\x00\x00\x00\x10moov" + b"\x00\x00\x00\x00trak",    # child size 0 = to parent end, then fine
    b"\x00\x00\x00",                                      # trailing bytes
])
def test_isobmff_hostile_trees_never_spin(tail):
    data = ftyp() + tail
    try:
        chat_media_isobmff.summarize_isobmff(io.BytesIO(data), len(data))
    except chat_media_isobmff.IsoBmffMalformed:
        pass


def test_isobmff_box_count_and_depth_bounded():
    many = ftyp() + b"".join(box(b"free") for _ in range(chat_media_isobmff.MAX_BOXES + 1))
    with pytest.raises(chat_media_isobmff.IsoBmffMalformed):
        chat_media_isobmff.summarize_isobmff(io.BytesIO(many), len(many))
    nested = box(b"mvhd", b"")
    for _ in range(chat_media_isobmff.MAX_DEPTH + 2):
        nested = box(b"moov", nested)
    with pytest.raises(chat_media_isobmff.IsoBmffMalformed):
        chat_media_isobmff.summarize_isobmff(io.BytesIO(nested), len(nested))


def test_isobmff_huge_trun_sample_count_bounded():
    from test_chat_media_helpers import full_box  # noqa: E402
    import struct
    trun = full_box(b"trun", struct.pack(">I", 2 ** 31), flags=0x000)
    tfhd = full_box(b"tfhd", struct.pack(">I", 1))
    data = ftyp() + box(b"moof", box(b"traf", tfhd + trun))
    with pytest.raises(chat_media_isobmff.IsoBmffMalformed):
        chat_media_isobmff.summarize_isobmff(io.BytesIO(data), len(data))


# --- video ----------------------------------------------------------------------

def test_video_mp4_and_mov(chat_dir):
    mp4 = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_mp4(2.0)), "video", None, None)
    assert (mp4["mime"], mp4["ext"], mp4["width"], mp4["height"], mp4["duration_s"]) == ("video/mp4", ".mp4", 640, 360, 2.0)
    mov = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_mp4(major=b"qt  ")), "video", None, None)
    assert (mov["mime"], mov["ext"]) == ("video/quicktime", ".mov")
    with pytest.raises(chat_media_store.MediaRejected):
        chat_media_store.finalize_upload(chat_dir, stage(chat_dir, make_jpeg_header()), "video", None, None)


# --- documents ------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("Report Q3.PDF", "Report Q3.pdf"),
    ("../../etc/passwd.txt", "etcpasswd.txt"),
    ("...hidden.md", "hidden.md"),
    ("na\u0308me  with   spaces.csv", "nme with spaces.csv"),
    ("evil\r\nX-Header: 1.txt", "evilX-Header 1.txt"),
    ("a" * 300 + ".json", "a" * 115 + ".json"),
    ("archive.zip", None), (".pdf", "document.pdf"), ("noext", None), ("\u202ereport.txt", "report.txt"), (5, None),
])
def test_document_name_sanitizing(raw, expected):
    assert sanitize_document_name(raw) == expected


def test_documents_checked_by_content(chat_dir):
    pdf = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, b"%PDF-1.4\n..."), "document", "a.pdf", None)
    assert (pdf["mime"], pdf["ext"], pdf["name"]) == ("application/pdf", ".pdf", "a.pdf")
    doc = chat_media_store.finalize_upload(chat_dir, stage(chat_dir, '{"k": "é"}'.encode()), "document", "d.json", None)
    assert (doc["mime"], doc["ext"]) == ("application/json", ".json")
    # the JSON document's content `<id>.json` and its sidecar `<id>.meta.json` coexist
    assert {doc["media_id"] + ".json", doc["media_id"] + ".meta.json"} <= set(store_files(chat_dir))
    assert chat_media_store.read_sidecar(chat_dir, doc["media_id"]) == doc
    for data, name, reason in ((b"<html>", "x.pdf", "not_pdf"), (b"ab\x00cd", "x.txt", "nul_byte"),
                               (b"\xff\xfe bad", "x.md", "not_utf8"), (b"ok", "x.zip", "bad_name"),
                               (b"ok", None, "bad_name")):
        with pytest.raises(chat_media_store.MediaRejected) as rejected:
            chat_media_store.finalize_upload(chat_dir, stage(chat_dir, data), "document", name, None)
        assert rejected.value.reason == reason


def test_utf8_split_across_read_chunks_is_valid(chat_dir):
    text = ("x" * (64 * 1024 - 1) + "é" * 10).encode("utf-8")
    assert chat_media_store.finalize_upload(chat_dir, stage(chat_dir, text), "document", "t.txt", None)["size"] == len(text)


def test_finalize_refuses_temp_outside_tmp_dir(chat_dir, tmp_path):
    outside = tmp_path / "x.part"
    outside.write_bytes(make_jpeg_header())
    with pytest.raises(chat_media_store.MediaRejected):
        chat_media_store.finalize_upload(chat_dir, outside, "photo", None, None)


# --- sidecars -------------------------------------------------------------------

def make_upload(chat_dir: Path, data: bytes = None) -> dict:
    return chat_media_store.finalize_upload(chat_dir, stage(chat_dir, data or make_jpeg_header()), "photo", None, None)


def test_read_sidecar_id_regex(chat_dir):
    media_id = make_upload(chat_dir)["media_id"]
    for bad in (media_id + "\n", media_id.upper(), media_id[:-1], "../" + media_id, media_id + "0", None, 7):
        assert chat_media_store.read_sidecar(chat_dir, bad) is None


def test_read_sidecar_refuses_symlink_and_bad_fields(chat_dir, tmp_path):
    sidecar = make_upload(chat_dir)
    path = chat_media_store.sidecar_path(chat_dir, sidecar["media_id"])
    original = path.read_bytes()
    elsewhere = tmp_path / "planted.json"
    elsewhere.write_bytes(original)
    path.unlink()
    os.symlink(str(elsewhere), str(path))
    assert chat_media_store.read_sidecar(chat_dir, sidecar["media_id"]) is None
    path.unlink()
    for change in ({"mime": "text/html"}, {"ext": ".html"}, {"kind": "script"}, {"size": -1}, {"v": 2},
                   {"media_id": "0" * 24}, {"state": "done"}, {"name": "x.pdf"}, {"width": True},
                   {"client_msg_id": "bad id!"}, {"origin": "outbound", "state": "pending"},
                   {"mime": "image/png", "ext": ".png"}, {"extra": 1}):
        record = dict(json.loads(original), **change)
        path.write_text(json.dumps(record))
        assert chat_media_store.read_sidecar(chat_dir, sidecar["media_id"]) is None, change
    path.write_bytes(b"{" * 5000)
    assert chat_media_store.read_sidecar(chat_dir, sidecar["media_id"]) is None


def test_open_content_refuses_symlink_and_size_mismatch(chat_dir, tmp_path):
    sidecar = make_upload(chat_dir)
    content = chat_media_store.content_path(chat_dir, sidecar)
    content.write_bytes(b"\xff\xd8\xff" + b"x" * 5)
    with pytest.raises(PermissionError):
        chat_media_store.open_content(chat_dir, sidecar)
    secret = tmp_path / "secret"
    secret.write_bytes(b"s" * sidecar["size"])
    content.unlink()
    os.symlink(str(secret), str(content))
    with pytest.raises(OSError):
        chat_media_store.open_content(chat_dir, sidecar)


def test_mark_sent_idempotent_per_message(chat_dir):
    sidecar = make_upload(chat_dir)
    sent = chat_media_store.mark_sent(chat_dir, sidecar["media_id"], "message_0001")
    assert (sent["state"], sent["client_msg_id"]) == ("sent", "message_0001")
    assert chat_media_store.mark_sent(chat_dir, sidecar["media_id"], "message_0001")["state"] == "sent"
    with pytest.raises(chat_media_store.MediaRejected):
        chat_media_store.mark_sent(chat_dir, sidecar["media_id"], "message_0002")
    with pytest.raises(chat_media_store.MediaRejected):
        chat_media_store.mark_sent(chat_dir, "f" * 24, "message_0001")


# --- outbound -------------------------------------------------------------------

@pytest.mark.parametrize("data,mime,ext,dims", [
    (make_png(12, 34), "image/png", ".png", (12, 34)),
    (make_gif(5, 7), "image/gif", ".gif", (5, 7)),
    (make_webp_vp8x(9, 11), "image/webp", ".webp", (9, 11)),
    (make_jpeg_header(8, 6), "image/jpeg", ".jpg", (8, 6)),
])
def test_outbound_photo_stored_as_is_with_event(chat_dir, tmp_path, data, mime, ext, dims):
    source = tmp_path / "shot.bin"
    source.write_bytes(data)
    event = chat_media_store.store_outbound_media(chat_dir, source, "Daily run done")
    assert (event["type"], event["origin"], event["body"]) == ("media", "delivery", "Daily run done")
    assert "turn_id" not in event
    meta = event["meta"]
    assert (meta["kind"], meta["mime"], meta["size"], (meta["width"], meta["height"])) == ("photo", mime, len(data), dims)
    sidecar = chat_media_store.read_sidecar(chat_dir, meta["media_id"])
    assert (sidecar["origin"], sidecar["state"], sidecar["ext"]) == ("outbound", "sent", ext)
    assert chat_media_store.content_path(chat_dir, sidecar).read_bytes() == data
    assert source.exists()   # copied, never moved


def test_outbound_video_and_rejections(chat_dir, tmp_path):
    video = tmp_path / "clip.mov"
    video.write_bytes(make_mp4(major=b"qt  "))
    event = chat_media_store.store_outbound_media(chat_dir, video, None)
    assert event.get("body") is None and event["meta"]["kind"] == "video" and event["meta"]["mime"] == "video/quicktime"
    link = tmp_path / "link.png"
    os.symlink(str(video), str(link))
    for path in (link, tmp_path / "missing.png", tmp_path):
        with pytest.raises(chat_media_store.MediaRejected):
            chat_media_store.store_outbound_media(chat_dir, path, "x")
    html = tmp_path / "page.png"
    html.write_bytes(b"<html>")
    with pytest.raises(chat_media_store.MediaRejected):
        chat_media_store.store_outbound_media(chat_dir, html, "x")
    events = list(chat_event_log.iter_log_events(chat_dir / chat_event_log.LOG_FILENAME))
    assert len(events) == 1
    assert list(chat_media_store.temp_dir_of(chat_dir).iterdir()) == []


def test_outbound_photo_over_cap(chat_dir, tmp_path):
    big = tmp_path / "big.png"
    big.write_bytes(make_png() + b"\x00" * chat_media_store.OUTBOUND_CAPS["photo"])
    with pytest.raises(chat_media_store.MediaRejected):
        chat_media_store.store_outbound_media(chat_dir, big, None)


# --- sweep ----------------------------------------------------------------------

def age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(str(path), (then, then), follow_symlinks=False)


def set_created(chat_dir: Path, sidecar: dict, seconds_ago: float) -> None:
    record = dict(chat_media_store.read_sidecar(chat_dir, sidecar["media_id"]), created=time.time() - seconds_ago)
    chat_media_store.write_sidecar(chat_dir, record)


def test_sweep_rules(chat_dir, tmp_path):
    fresh_pending = make_upload(chat_dir)
    old_pending = make_upload(chat_dir)
    set_created(chat_dir, old_pending, 3 * 3600)
    sent_recent = make_upload(chat_dir)
    chat_media_store.mark_sent(chat_dir, sent_recent["media_id"], "message_0001")
    sent_old = make_upload(chat_dir)
    chat_media_store.mark_sent(chat_dir, sent_old["media_id"], "message_0002")
    set_created(chat_dir, sent_old, 31 * 86400)
    media_dir = chat_media_store.media_dir_of(chat_dir)
    orphan = media_dir / ("a" * 24 + ".jpg")
    orphan.write_bytes(b"x")
    age(orphan, 2 * 3600)
    young_orphan = media_dir / ("b" * 24 + ".jpg")
    young_orphan.write_bytes(b"x")
    old_temp = chat_media_store.temp_dir_of(chat_dir) / "old.part"
    old_temp.write_bytes(b"x")
    age(old_temp, 2 * 3600)
    young_temp = chat_media_store.temp_dir_of(chat_dir) / "young.part"
    young_temp.write_bytes(b"x")
    outside = tmp_path / "keep-me"
    outside.write_bytes(b"precious")
    planted = media_dir / ("c" * 24 + ".png")
    os.symlink(str(outside), str(planted))
    age(planted, 2 * 3600)
    foreign_name = media_dir / "README"
    foreign_name.write_bytes(b"x")
    age(foreign_name, 9 * 86400)

    counts = chat_media_store.sweep_media(chat_dir, time.time())
    assert counts == {"tmp": 1, "pending": 1, "expired": 1, "over_budget": 0, "orphans": 2}
    assert chat_media_store.read_sidecar(chat_dir, fresh_pending["media_id"]) is not None
    assert chat_media_store.read_sidecar(chat_dir, sent_recent["media_id"]) is not None
    for gone in (old_pending, sent_old):
        assert chat_media_store.read_sidecar(chat_dir, gone["media_id"]) is None
        assert not chat_media_store.content_path(chat_dir, gone).exists()
    assert not orphan.exists() and young_orphan.exists() and not old_temp.exists() and young_temp.exists()
    assert not os.path.lexists(planted) and outside.read_bytes() == b"precious"   # the link, never its target
    assert foreign_name.exists()


def test_sweep_over_budget_removes_oldest_sent_first(chat_dir):
    items = []
    for index in range(3):
        sidecar = make_upload(chat_dir)
        chat_media_store.mark_sent(chat_dir, sidecar["media_id"], "message_000%d" % index)
        set_created(chat_dir, sidecar, 2 * 3600 + 1000 - index * 100)   # past the 1 h "young" protection
        age(chat_media_store.sidecar_path(chat_dir, sidecar["media_id"]), 2 * 3600)
        items.append(sidecar)
    size = items[0]["size"]
    with mock.patch.object(chat_media_sweep, "STORE_BUDGET_BYTES", size * 2):
        counts = chat_media_store.sweep_media(chat_dir, time.time())
    assert counts["over_budget"] == 1
    assert chat_media_store.read_sidecar(chat_dir, items[0]["media_id"]) is None
    assert all(chat_media_store.read_sidecar(chat_dir, item["media_id"]) for item in items[1:])


def test_sweep_missing_or_symlinked_store_is_a_noop(tmp_path):
    chat = tmp_path / "chat"
    chat.mkdir(mode=0o700)
    assert sum(chat_media_store.sweep_media(chat, time.time()).values()) == 0
    target = tmp_path / "target"
    target.mkdir()
    (target / ("d" * 24 + ".jpg")).write_bytes(b"x")
    os.symlink(str(target), str(chat / "media"))
    assert sum(chat_media_store.sweep_media(chat, time.time() + 10 ** 7).values()) == 0
    assert (target / ("d" * 24 + ".jpg")).exists()
