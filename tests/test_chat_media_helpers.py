"""Byte builders for the chat media tests (no test cases here): ISO-BMFF boxes, PNG, JPEG, GIF, WebP.

Every file is synthesized in memory (a real AAC file via macOS `afconvert`), so the tests need no fixtures and no network.
"""

import math
import struct
import subprocess
import tempfile
import wave
import zlib
from pathlib import Path
from typing import List, Optional


def box(box_type: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I", 8 + len(payload)) + box_type + payload


def full_box(box_type: bytes, payload: bytes, version: int = 0, flags: int = 0) -> bytes:
    return box(box_type, bytes([version]) + flags.to_bytes(3, "big") + payload)


def ftyp(major: bytes = b"M4A ", compatible: Optional[List[bytes]] = None) -> bytes:
    return box(b"ftyp", major + b"\x00\x00\x02\x00" + b"".join(compatible or [b"isom", b"mp42"]))


def mvhd(timescale: int, duration: int) -> bytes:
    return full_box(b"mvhd", struct.pack(">IIII", 0, 0, timescale, duration) + b"\x00" * 80)


def tkhd(track_id: int, width: int = 0, height: int = 0) -> bytes:
    payload = struct.pack(">IIIII", 0, 0, track_id, 0, 0) + b"\x00" * 8 + b"\x00" * 8 + b"\x00" * 36
    payload += struct.pack(">II", width << 16, height << 16)
    return full_box(b"tkhd", payload)


def mdhd(timescale: int) -> bytes:
    return full_box(b"mdhd", struct.pack(">IIII", 0, 0, timescale, 0) + b"\x00\x00\x00\x00")


def hdlr(handler_type: bytes) -> bytes:
    return full_box(b"hdlr", b"\x00" * 4 + handler_type + b"\x00" * 12 + b"h\x00")


def audio_stbl(sample_rate: int, sample_count: int, sample_delta: int = 1024, codec: bytes = b"mp4a") -> bytes:
    """An `stbl` with one sound sample entry (no esds: the entry's rate is used), one stts entry and an stsz."""
    entry_fields = b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 8 + struct.pack(">HHHH", 1, 16, 0, 0)
    entry = box(codec, entry_fields + struct.pack(">I", sample_rate << 16))
    stsd = full_box(b"stsd", struct.pack(">I", 1) + entry)
    stts = full_box(b"stts", struct.pack(">III", 1, sample_count, sample_delta) if sample_count else struct.pack(">I", 0))
    stsz = full_box(b"stsz", struct.pack(">II", 100, sample_count))
    return box(b"stbl", stsd + stts + stsz)


def trak(track_id: int, handler_type: bytes, timescale: int = 48000, width: int = 0, height: int = 0,
         stbl: bytes = b"") -> bytes:
    mdia = box(b"mdia", mdhd(timescale) + hdlr(handler_type) + box(b"minf", stbl))
    return box(b"trak", tkhd(track_id, width, height) + mdia)


def trex(track_id: int, default_duration: int) -> bytes:
    return full_box(b"trex", struct.pack(">IIIII", track_id, 1, default_duration, 0, 0))


def fragment(track_id: int, sample_durations: List[int]) -> bytes:
    tfhd = full_box(b"tfhd", struct.pack(">I", track_id), flags=0x020000)
    entries = b"".join(struct.pack(">I", duration) for duration in sample_durations)
    trun = full_box(b"trun", struct.pack(">I", len(sample_durations)) + entries, flags=0x100)
    return box(b"moof", full_box(b"mfhd", struct.pack(">I", 1)) + box(b"traf", tfhd + trun)) + box(b"mdat", b"\x00" * 16)


def make_m4a(seconds: float = 3.0, fragmented: bool = False, with_video: bool = False,
             major: bytes = b"M4A ", timescale: int = 48000) -> bytes:
    """A minimal AAC M4A of round(seconds) worth of 1024-frame samples: mvhd + stts/stsz, or
    (fragmented) mvhd 0, empty tables, trex + moof/trun samples. Not decodable (no real audio)."""
    samples = int(round(seconds * timescale / 1024))
    tracks = trak(1, b"soun", timescale, stbl=audio_stbl(timescale, 0 if fragmented else samples))
    if with_video:
        tracks += trak(2, b"vide", 600, 640, 480)
    if not fragmented:
        return ftyp(major) + box(b"moov", mvhd(1000, int(seconds * 1000)) + tracks) + box(b"mdat", b"\x00" * 64)
    moov = box(b"moov", mvhd(1000, 0) + tracks + box(b"mvex", trex(1, 1024)))
    return ftyp(b"iso5", [b"iso6", b"mp41"]) + moov + fragment(1, [1024] * samples)


def make_mp4(seconds: float = 2.0, major: bytes = b"isom", width: int = 640, height: int = 360) -> bytes:
    tracks = trak(1, b"vide", 600, width, height) + trak(2, b"soun", 48000)
    return ftyp(major, [b"isom", b"mp42"]) + box(b"moov", mvhd(600, int(seconds * 600)) + tracks) + box(b"mdat", b"\x00" * 64)


def make_png(width: int = 40, height: int = 30) -> bytes:
    raw = b"".join(b"\x00" + b"\x20\x80\xc0" * width for _ in range(height))

    def chunk(chunk_type: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", zlib.crc32(chunk_type + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def make_jpeg_header(width: int = 64, height: int = 48, padding: int = 100) -> bytes:
    """Not decodable, but structurally a JPEG: SOI, an APP1 segment, SOF0 with the size, EOI."""
    app1 = b"\xff\xe1" + struct.pack(">H", 2 + padding) + b"\x00" * padding
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app1 + sof0 + b"\xff\xd9"


def make_gif(width: int = 5, height: int = 7) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00" + b";"


def make_webp_vp8x(width: int = 9, height: int = 11) -> bytes:
    vp8x = b"VP8X" + struct.pack("<I", 10) + b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    return b"RIFF" + struct.pack("<I", 4 + len(vp8x)) + b"WEBP" + vp8x


AFCONVERT_BINARY = "/usr/bin/afconvert"
REAL_AUDIO_SAMPLE_RATE = 16000
_REAL_M4A_CACHE = {}


def make_real_m4a(seconds: float) -> bytes:
    """A real AAC .m4a of `seconds` of tone (stdlib `wave` + macOS `afconvert`), so `afinfo` can read it."""
    key = round(seconds, 3)
    if key not in _REAL_M4A_CACHE:
        with tempfile.TemporaryDirectory(prefix="real-m4a-") as work:
            wav_path, m4a_path = Path(work) / "tone.wav", Path(work) / "tone.m4a"
            frames = int(seconds * REAL_AUDIO_SAMPLE_RATE)
            samples = b"".join(struct.pack("<h", int(8000 * math.sin(index / 8.0))) for index in range(frames))
            with wave.open(str(wav_path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(REAL_AUDIO_SAMPLE_RATE)
                wav.writeframes(samples)
            subprocess.run([AFCONVERT_BINARY, "-f", "m4af", "-d", "aac", str(wav_path), str(m4a_path)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            _REAL_M4A_CACHE[key] = m4a_path.read_bytes()
    return _REAL_M4A_CACHE[key]
