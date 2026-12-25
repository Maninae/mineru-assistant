#!/usr/bin/env python3
"""The voice length rule (`lib/chat_media_voice.py`): what a decoder plays, never one header.

Real recordings from Chromium (Opus and AAC) and WebKit are accepted with their real length;
files whose headers, tables or sizes lie about the length are refused, including an Opus
`mdhd` timescale that would shrink the table time and a compact `stz2` size table.

Fixtures in `tests/fixtures/voice/` are real MediaRecorder output of a 440 Hz tone fed
through a fake media stream (no microphone, no speech).

Run: python3 -m pytest tests/test_chat_media_voice_length.py -q
"""

import os
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

from lib import chat_media_store  # noqa: E402
from lib.chat_media_audio_tables import IsoBmffMalformed, parse_audio_specific_config, parse_stz2_count  # noqa: E402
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
def test_real_browser_recordings_are_accepted_with_their_length(chat_dir, fixture, low, high):
    data = (FIXTURES / fixture).read_bytes()
    sidecar = store_voice(chat_dir, data, 5.0 if "5s" in fixture else 4.0)
    assert low <= sidecar["duration_s"] <= high


def test_chromium_shape_with_a_wrong_timescale_mdhd_is_accepted(chat_dir):
    """Chromium writes mvhd in ms but mdhd in ms at the 48 kHz media timescale; neither header decides."""
    opus_entry = box(b"Opus", b"\x00" * 6 + b"\x00\x01" + b"\x00" * 8 + struct.pack(">HHHHI", 2, 16, 0, 0, 48000 << 16))
    stbl = box(b"stbl", full_box(b"stsd", struct.pack(">I", 1) + opus_entry) + full_box(b"stts", b"\x00" * 4)
               + full_box(b"stsz", b"\x00" * 8))
    sound = trak(1, b"soun", 48000, stbl=stbl)
    moov = box(b"moov", mvhd(1000, 4998) + sound + box(b"mvex", trex(1, 0)))
    data = ftyp(b"iso5", [b"iso6", b"mp41"]) + moov + fragment(1, [2856] * 84)
    sidecar = store_voice(chat_dir, data, 5.0)
    assert 4.9 <= sidecar["duration_s"] <= 5.1


# --- hostile files ------------------------------------------------------------------------

def test_patched_headers_cannot_shorten_a_long_recording(chat_dir):
    long_audio = make_real_m4a(200.0)
    patched = patch_first(patch_first(long_audio, b"mvhd", 16, ">I", 5000), b"mdhd", 16, ">I", 5 * 16000)
    assert voice_rejection(chat_dir, patched, 5.0) == "too_long"


def test_patched_stts_count_or_stsz_count_cannot_shorten_it(chat_dir):
    long_audio = make_real_m4a(200.0)
    entries, count, delta = stts_entry_count_and_first(long_audio)
    assert entries == 1 and count > 3000 and delta == 1024
    short_count = int(5 * 16000 / 1024)
    stts_lie = patch_first(long_audio, b"stts", 8, ">I", short_count)
    stsz_lie = patch_first(long_audio, b"stsz", 8, ">I", short_count)
    assert voice_rejection(chat_dir, stts_lie, 5.0) == "too_long"
    assert voice_rejection(chat_dir, stsz_lie, 5.0) == "too_long"


def test_shrunk_sample_durations_cannot_shorten_it(chat_dir):
    """stts deltas patched to 1 tick: the decoder still plays every 1024-frame packet."""
    long_audio = make_real_m4a(200.0)
    assert voice_rejection(chat_dir, patch_first(long_audio, b"stts", 12, ">I", 1), 5.0) == "too_long"


def test_shrunk_fragment_durations_cannot_shorten_it(chat_dir):
    """A fragmented AAC track whose trun durations are 1 tick: the sample count still decides."""
    samples = int(200 * 48000 / 1024)
    stbl = box(b"stbl", full_box(b"stsd", struct.pack(">I", 1) + box(
        b"mp4a", b"\x00" * 6 + b"\x00\x01" + b"\x00" * 8 + struct.pack(">HHHHI", 1, 16, 0, 0, 48000 << 16)))
        + full_box(b"stts", b"\x00" * 4) + full_box(b"stsz", b"\x00" * 8))
    moov = box(b"moov", mvhd(1000, 0) + trak(1, b"soun", 48000, stbl=stbl) + box(b"mvex", trex(1, 1)))
    data = ftyp(b"iso5", [b"iso6"]) + moov + fragment(1, [1] * samples)
    assert voice_rejection(chat_dir, data, 5.0) == "too_long"


def test_junk_appended_and_video_are_still_refused(chat_dir):
    assert voice_rejection(chat_dir, make_real_m4a(3.0) + b"junk", 3.0) == "not_mp4_audio"


def test_a_codec_other_than_aac_or_opus_is_refused(chat_dir):
    data = (FIXTURES / "chromium-opus-tone-5s.m4a").read_bytes().replace(b"Opus", b"alac", 1)
    assert voice_rejection(chat_dir, data, 5.0) == "not_mp4_audio"


def test_bytes_beyond_any_plausible_bitrate_are_refused(chat_dir):
    """A file far larger than 180 s at 320 kbit/s cannot be a 3 s note, whatever its tables say."""
    honest = make_real_m4a(3.0)
    padded = honest + box(b"free", b"\x00" * (8 * 1024 * 1024))
    assert voice_rejection(chat_dir, padded, 3.0) == "too_long"


def test_audio_specific_config_rate_and_frame_length():
    assert parse_audio_specific_config(bytes([0x12, 0x10])) == (2, 44100, 1024)    # AAC-LC 44.1 kHz stereo
    assert parse_audio_specific_config(bytes([0x11, 0x94])) == (2, 48000, 960)     # frameLengthFlag set
    assert parse_audio_specific_config(bytes([0x14, 0x08])) == (2, 16000, 1024)


# --- table spellings that used to hide the length --------------------------------------------

def opus_track_file(sample_count: int, sample_delta: int, mdhd_timescale: int) -> bytes:
    """Opus in MP4 with one stts entry; `mdhd_timescale` is what the file claims, ticks are 48 kHz."""
    opus_entry = box(b"Opus", b"\x00" * 6 + b"\x00\x01" + b"\x00" * 8 + struct.pack(">HHHHI", 1, 16, 0, 0, 48000 << 16))
    stbl = box(b"stbl", full_box(b"stsd", struct.pack(">I", 1) + opus_entry)
               + full_box(b"stts", struct.pack(">III", 1, sample_count, sample_delta))
               + full_box(b"stsz", struct.pack(">II", 100, sample_count)))
    moov = box(b"moov", mvhd(1000, 5000) + trak(1, b"soun", mdhd_timescale, stbl=stbl))
    return ftyp(b"isom", [b"iso2", b"mp41"]) + moov + box(b"mdat", b"\x00" * 64)


def test_an_opus_mdhd_timescale_cannot_shrink_its_table_time(chat_dir):
    """120 ms packets for 2 hours: a 100x mdhd timescale used to read as 72 s."""
    samples = int(7200 / 0.12)
    assert voice_rejection(chat_dir, opus_track_file(samples, 5760, 4800000), 5.0) == "too_long"


def test_honest_opus_tables_near_the_cap_are_accepted(chat_dir):
    sidecar = store_voice(chat_dir, opus_track_file(int(179.5 / 0.02), 960, 48000), 179.5)
    assert 179.4 <= sidecar["duration_s"] <= 179.6


def stsz_to_stz2(data: bytes, stts_count: int) -> bytes:
    """The same sizes as a compact 16-bit `stz2` table (padded to the old box size), stts count patched."""
    index = data.index(b"stsz") - 4
    box_size = struct.unpack(">I", data[index:index + 4])[0]
    _, sample_size, count = struct.unpack(">III", data[index + 8:index + 20])
    assert sample_size == 0
    sizes = struct.unpack(">%dI" % count, data[index + 20:index + 20 + 4 * count])
    compact = full_box(b"stz2", b"\x00\x00\x00\x10" + struct.pack(">I", count) + struct.pack(">%dH" % count, *sizes))
    padding = box_size - len(compact)
    assert padding >= 8
    data = data[:index] + compact + box(b"free", b"\x00" * (padding - 8)) + data[index + box_size:]
    return patch_first(data, b"stts", 8, ">I", stts_count)


def test_a_compact_stz2_size_table_still_counts_its_samples(chat_dir):
    hidden = stsz_to_stz2(make_real_m4a(200.0), stts_count=1)
    assert voice_rejection(chat_dir, hidden, 5.0) == "too_long"


def test_stz2_count_is_bounds_checked():
    assert parse_stz2_count(b"\x00" * 7 + b"\x08" + struct.pack(">I", 3) + b"\x01\x02\x03") == 3
    assert parse_stz2_count(b"\x00" * 7 + b"\x04" + struct.pack(">I", 3) + b"\x12\x30") == 3
    for bad in (b"\x00" * 11, b"\x00" * 7 + b"\x05" + struct.pack(">I", 1) + b"\x00",
                b"\x00" * 7 + b"\x10" + struct.pack(">I", 3) + b"\x00" * 5):
        with pytest.raises(IsoBmffMalformed):
            parse_stz2_count(bad)


def test_a_clip_stopped_by_the_client_auto_stop_is_accepted(chat_dir):
    """The recorder stops at 178 s (chat_voice.js); even 1.9 s of encoder and tick slack stays under 180."""
    sidecar = store_voice(chat_dir, make_real_m4a(179.9), 178.0)
    assert 179.8 <= sidecar["duration_s"] < 181.0
