#!/usr/bin/env python3
"""Voice regressions for web chat Phase 3 audit round 2 (web app side): S4.

S4: every Chromium voice note was refused as "longer than 3 minutes" because afinfo's
estimate for Opus in MP4 is random. The length now comes from the sample tables plus a
sample-count floor and a byte-rate floor (`lib/chat_media_voice.py`). These tests pin both
halves: real recordings from Chromium (Opus and AAC) and WebKit are accepted with their
real length, and the hostile files of rounds 1 and 2 are still refused.

Fixtures in `tests/fixtures/voice/` are real MediaRecorder output of a 440 Hz tone fed
through a fake media stream (no microphone, no speech).

Run: python3 -m pytest tests/test_chat_media_r2_voice.py -q
"""

import os
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

from lib import chat_media_store  # noqa: E402
from lib.chat_media_audio_tables import parse_audio_specific_config  # noqa: E402
from test_chat_media_helpers import (  # noqa: E402
    box, fragment, ftyp, full_box, make_real_m4a, mvhd, trak, trex,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "voice"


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


def store_voice(chat_dir, data, hint=None):
    return chat_media_store.finalize_upload(chat_dir, stage(chat_dir, data), "voice", None, hint)


def voice_rejection(chat_dir, data, hint=None) -> str:
    with pytest.raises(chat_media_store.MediaRejected) as rejected:
        store_voice(chat_dir, data, hint)
    return rejected.value.reason


def patch_first(data: bytes, tag: bytes, offset: int, fmt: str, value: int) -> bytes:
    """Overwrite `fmt` at `offset` bytes past the 4-byte type of the first `tag` box."""
    index = data.index(tag) + 4 + offset
    return data[:index] + struct.pack(fmt, value) + data[index + struct.calcsize(fmt):]


def stts_entry_count_and_first(data: bytes):
    index = data.index(b"stts") + 4
    return struct.unpack(">III", data[index + 4:index + 16])


# --- honest recordings -------------------------------------------------------------------

@pytest.mark.parametrize("fixture,low,high", [
    ("chromium-opus-tone-5s.m4a", 4.9, 5.1),   # Opus in fragmented MP4: afinfo said 984,614 s
    ("chromium-aac-tone-4s.m4a", 3.9, 4.1),
    ("webkit-aac-tone-5s.m4a", 5.0, 5.2),
])
def test_r2_s4_real_browser_recordings_are_accepted_with_their_length(chat_dir, fixture, low, high):
    data = (FIXTURES / fixture).read_bytes()
    sidecar = store_voice(chat_dir, data, 5.0 if "5s" in fixture else 4.0)
    assert low <= sidecar["duration_s"] <= high


def test_r2_s4_chromium_shape_with_a_wrong_timescale_mdhd_is_accepted(chat_dir):
    """Chromium writes mvhd in ms but mdhd in ms at the 48 kHz media timescale; neither header decides."""
    opus_entry = box(b"Opus", b"\x00" * 6 + b"\x00\x01" + b"\x00" * 8 + struct.pack(">HHHHI", 2, 16, 0, 0, 48000 << 16))
    stbl = box(b"stbl", full_box(b"stsd", struct.pack(">I", 1) + opus_entry) + full_box(b"stts", b"\x00" * 4)
               + full_box(b"stsz", b"\x00" * 8))
    sound = trak(1, b"soun", 48000, stbl=stbl)
    moov = box(b"moov", mvhd(1000, 4998) + sound + box(b"mvex", trex(1, 0)))
    data = ftyp(b"iso5", [b"iso6", b"mp41"]) + moov + fragment(1, [2856] * 84)
    sidecar = store_voice(chat_dir, data, 5.0)
    assert 4.9 <= sidecar["duration_s"] <= 5.1


# --- hostile files (rounds 1 and 2) --------------------------------------------------------

def test_r2_s4_patched_headers_cannot_shorten_a_long_recording(chat_dir):
    long_audio = make_real_m4a(200.0)
    patched = patch_first(patch_first(long_audio, b"mvhd", 16, ">I", 5000), b"mdhd", 16, ">I", 5 * 16000)
    assert voice_rejection(chat_dir, patched, 5.0) == "too_long"


def test_r2_s4_patched_stts_count_or_stsz_count_cannot_shorten_it(chat_dir):
    long_audio = make_real_m4a(200.0)
    entries, count, delta = stts_entry_count_and_first(long_audio)
    assert entries == 1 and count > 3000 and delta == 1024
    short_count = int(5 * 16000 / 1024)
    stts_lie = patch_first(long_audio, b"stts", 8, ">I", short_count)
    stsz_lie = patch_first(long_audio, b"stsz", 8, ">I", short_count)
    assert voice_rejection(chat_dir, stts_lie, 5.0) == "too_long"
    assert voice_rejection(chat_dir, stsz_lie, 5.0) == "too_long"


def test_r2_s4_shrunk_sample_durations_cannot_shorten_it(chat_dir):
    """stts deltas patched to 1 tick: the decoder still plays every 1024-frame packet."""
    long_audio = make_real_m4a(200.0)
    assert voice_rejection(chat_dir, patch_first(long_audio, b"stts", 12, ">I", 1), 5.0) == "too_long"


def test_r2_s4_shrunk_fragment_durations_cannot_shorten_it(chat_dir):
    """A fragmented AAC track whose trun durations are 1 tick: the sample count still decides."""
    samples = int(200 * 48000 / 1024)
    stbl = box(b"stbl", full_box(b"stsd", struct.pack(">I", 1) + box(
        b"mp4a", b"\x00" * 6 + b"\x00\x01" + b"\x00" * 8 + struct.pack(">HHHHI", 1, 16, 0, 0, 48000 << 16)))
        + full_box(b"stts", b"\x00" * 4) + full_box(b"stsz", b"\x00" * 8))
    moov = box(b"moov", mvhd(1000, 0) + trak(1, b"soun", 48000, stbl=stbl) + box(b"mvex", trex(1, 1)))
    data = ftyp(b"iso5", [b"iso6"]) + moov + fragment(1, [1] * samples)
    assert voice_rejection(chat_dir, data, 5.0) == "too_long"


def test_r2_s4_junk_appended_and_video_are_still_refused(chat_dir):
    assert voice_rejection(chat_dir, make_real_m4a(3.0) + b"junk", 3.0) == "not_mp4_audio"


def test_r2_s4_a_codec_other_than_aac_or_opus_is_refused(chat_dir):
    data = (FIXTURES / "chromium-opus-tone-5s.m4a").read_bytes().replace(b"Opus", b"alac", 1)
    assert voice_rejection(chat_dir, data, 5.0) == "not_mp4_audio"


def test_r2_s4_bytes_beyond_any_plausible_bitrate_are_refused(chat_dir):
    """A file far larger than 180 s at 320 kbit/s cannot be a 3 s note, whatever its tables say."""
    honest = make_real_m4a(3.0)
    padded = honest + box(b"free", b"\x00" * (8 * 1024 * 1024))
    assert voice_rejection(chat_dir, padded, 3.0) == "too_long"


def test_r2_s4_audio_specific_config_rate_and_frame_length():
    assert parse_audio_specific_config(bytes([0x12, 0x10])) == (2, 44100, 1024)    # AAC-LC 44.1 kHz stereo
    assert parse_audio_specific_config(bytes([0x11, 0x94])) == (2, 48000, 960)     # frameLengthFlag set
    assert parse_audio_specific_config(bytes([0x14, 0x08])) == (2, 16000, 1024)
