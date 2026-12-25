"""Bounded ISO-BMFF (MP4 / MOV / M4A / HEIC) box walking for the web chat media store.

What it answers for an untrusted file, without ever trusting a box size:
  - the `ftyp` brands (major + compatible),
  - which track handler types exist (`soun`, `vide`, ...),
  - the presentation duration in seconds: `moov/mvhd`, else `moov/mvex/mehd`,
    else the sum of fragment sample durations (`moof/traf/tfhd` + `trun`, with
    `trex` defaults and the track's `mdhd` timescale; Safari's MediaRecorder
    writes fragmented MP4 whose mvhd duration is 0),
  - the first video track's display width/height (`tkhd`, 16.16 fixed point),
  - per track: the sample entry (`stsd`, via `lib/chat_media_audio_tables.py`), the
    `stts` sample count and ticks, the `stsz` (or compact `stz2`) sample count, and the
    `mdhd` duration;
    per fragmented track: the `trun` sample count. The voice rule
    (`lib/chat_media_voice.py`) decides the length from these, never from one header.

Hostile-input rules (every one is a test):
  - A box must be >= 8 bytes (16 with a 64-bit size) and end inside its parent;
    `size == 0` means "to the end of the parent". Anything else stops the walk
    with `IsoBmffMalformed`, so a looping or truncated tree cannot spin.
  - At most MAX_BOXES boxes, MAX_DEPTH levels, MAX_PAYLOAD_READ bytes per box
    payload read, MAX_TRUN_SAMPLES fragment samples in total.

Python 3.9, stdlib only.
"""

import struct
from typing import BinaryIO, Dict, List, Optional, Set, Tuple

from lib.chat_media_audio_tables import (AudioSampleEntry, IsoBmffMalformed, parse_audio_sample_entry,
                                         parse_stsz_count, parse_stts, parse_stz2_count)

MAX_BOXES = 20000
MAX_DEPTH = 8
MAX_PAYLOAD_READ = 4 * 1024 * 1024
MAX_TRUN_SAMPLES = 2000000
FTYP_MAX_BYTES = 4096

CONTAINER_BOXES = frozenset({b"moov", b"trak", b"mdia", b"minf", b"mvex", b"moof", b"traf", b"edts", b"dinf"})
# Walked only when the caller asks for sample tables (voice); video uploads never descend into `stbl`.
SAMPLE_TABLE_BOXES = frozenset({b"stsd", b"stts", b"stsz", b"stz2"})
# Boxes whose payload this module parses (everything else is skipped by size).
PARSED_LEAF_BOXES = frozenset({b"mvhd", b"mehd", b"tkhd", b"mdhd", b"hdlr", b"trex", b"tfhd", b"trun"})


def read_ftyp_brands(handle: BinaryIO, file_size: int) -> Optional[List[bytes]]:
    """[major, compatible...] when the file starts with an `ftyp` box at offset 4, else None."""
    handle.seek(0)
    header = handle.read(8)
    if len(header) < 8 or header[4:8] != b"ftyp":
        return None
    size = struct.unpack(">I", header[:4])[0]
    if size < 16 or size > min(file_size, FTYP_MAX_BYTES):
        return None
    payload = handle.read(size - 8)
    if len(payload) != size - 8:
        return None
    brands = [payload[0:4]]
    for offset in range(8, len(payload) - 3, 4):   # skip minor_version
        brands.append(payload[offset:offset + 4])
    return brands


class TrackInfo:
    """What one `trak` told us."""

    __slots__ = ("track_id", "handler", "timescale", "width", "height", "media_duration",
                 "sample_entry", "stts_samples", "stts_ticks", "stsz_samples")

    def __init__(self) -> None:
        self.track_id: Optional[int] = None
        self.handler: Optional[bytes] = None
        self.timescale: Optional[int] = None
        self.width: Optional[int] = None
        self.height: Optional[int] = None
        self.media_duration: Optional[int] = None          # mdhd, in `timescale` ticks
        self.sample_entry: Optional[AudioSampleEntry] = None
        self.stts_samples: Optional[int] = None
        self.stts_ticks: Optional[int] = None
        self.stsz_samples: Optional[int] = None


class IsoBmffSummary:
    """Result of one walk (see the module docstring)."""

    def __init__(self) -> None:
        self.saw_moov = False
        self.tracks: List[TrackInfo] = []
        self.movie_timescale: Optional[int] = None
        self.movie_duration: Optional[int] = None
        self.fragment_duration: Optional[int] = None
        self.trex_default_duration: Dict[int, int] = {}
        self.fragment_ticks_by_track: Dict[int, int] = {}
        self.fragment_samples_by_track: Dict[int, int] = {}
        self.trun_samples = 0

    @property
    def handler_types(self) -> Set[bytes]:
        return {track.handler for track in self.tracks if track.handler is not None}

    def duration_seconds(self) -> Optional[float]:
        """mvhd, then mehd, then summed fragment durations of the longest track; None when unknown."""
        if self.movie_timescale:
            if self.movie_duration:
                return self.movie_duration / float(self.movie_timescale)
            if self.fragment_duration:
                return self.fragment_duration / float(self.movie_timescale)
        best: Optional[float] = None
        timescales = {track.track_id: track.timescale for track in self.tracks}
        for track_id, ticks in self.fragment_ticks_by_track.items():
            timescale = timescales.get(track_id) or self.movie_timescale
            if timescale and ticks:
                seconds = ticks / float(timescale)
                best = seconds if best is None else max(best, seconds)
        return best

    def video_dimensions(self) -> Tuple[Optional[int], Optional[int]]:
        for track in self.tracks:
            if track.handler == b"vide" and track.width and track.height:
                return track.width, track.height
        return None, None


class BoxWalker:
    """Depth-first walk over [start, end) of `handle`, filling an IsoBmffSummary."""

    def __init__(self, handle: BinaryIO, file_size: int, sample_tables: bool = False) -> None:
        self.handle = handle
        self.sample_tables = sample_tables
        self.file_size = file_size
        self.summary = IsoBmffSummary()
        self.box_count = 0
        self.current_track: Optional[TrackInfo] = None
        self.current_fragment_track: Optional[int] = None
        self.current_fragment_default: Optional[int] = None

    def read_exact(self, offset: int, length: int) -> bytes:
        self.handle.seek(offset)
        data = self.handle.read(length)
        if len(data) != length:
            raise IsoBmffMalformed("truncated read")
        return data

    def walk(self, start: int, end: int, depth: int, parent: bytes) -> None:
        if depth > MAX_DEPTH:
            raise IsoBmffMalformed("too deep")
        offset = start
        while offset < end:
            if end - offset < 8:
                raise IsoBmffMalformed("trailing bytes")
            self.box_count += 1
            if self.box_count > MAX_BOXES:
                raise IsoBmffMalformed("too many boxes")
            size, box_type = struct.unpack(">I4s", self.read_exact(offset, 8))
            header_size = 8
            if size == 1:
                if end - offset < 16:
                    raise IsoBmffMalformed("short largesize")
                size = struct.unpack(">Q", self.read_exact(offset + 8, 8))[0]
                header_size = 16
            elif size == 0:
                size = end - offset
            if size < header_size or offset + size > end:
                raise IsoBmffMalformed("box size out of bounds")
            self.visit(box_type, offset + header_size, offset + size, depth, parent)
            offset += size

    def visit(self, box_type: bytes, payload_start: int, payload_end: int, depth: int, parent: bytes) -> None:
        if box_type == b"moov" and depth == 0:
            self.summary.saw_moov = True
        if box_type == b"trak":
            self.current_track = TrackInfo()
            self.summary.tracks.append(self.current_track)
            self.walk(payload_start, payload_end, depth + 1, box_type)
            self.current_track = None
            return
        if box_type == b"traf":
            self.current_fragment_track, self.current_fragment_default = None, None
            self.walk(payload_start, payload_end, depth + 1, box_type)
            return
        if box_type in CONTAINER_BOXES or (box_type == b"stbl" and self.sample_tables):
            self.walk(payload_start, payload_end, depth + 1, box_type)
            return
        if box_type not in PARSED_LEAF_BOXES and not (box_type in SAMPLE_TABLE_BOXES and parent == b"stbl"):
            return
        length = payload_end - payload_start
        if length > MAX_PAYLOAD_READ:
            raise IsoBmffMalformed("leaf box too large to parse")
        payload = self.read_exact(payload_start, length)
        getattr(self, "parse_" + box_type.decode("ascii"))(payload, parent)

    # --- leaf parsers (payload = after the 8/16-byte box header) -------------

    @staticmethod
    def full_box_header(payload: bytes, minimum: int) -> Tuple[int, int]:
        if len(payload) < max(4, minimum):
            raise IsoBmffMalformed("full box too short")
        return payload[0], int.from_bytes(payload[1:4], "big")

    def parse_mvhd(self, payload: bytes, parent: bytes) -> None:
        version, _ = self.full_box_header(payload, 4)
        if version == 1:
            if len(payload) < 32:
                raise IsoBmffMalformed("mvhd v1 short")
            timescale, duration = struct.unpack(">IQ", payload[20:32])
        else:
            if len(payload) < 20:
                raise IsoBmffMalformed("mvhd v0 short")
            timescale, duration = struct.unpack(">II", payload[12:20])
        if duration in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
            duration = 0
        self.summary.movie_timescale, self.summary.movie_duration = timescale or None, duration

    def parse_mehd(self, payload: bytes, parent: bytes) -> None:
        version, _ = self.full_box_header(payload, 8)
        if version == 1:
            if len(payload) < 12:
                raise IsoBmffMalformed("mehd v1 short")
            self.summary.fragment_duration = struct.unpack(">Q", payload[4:12])[0]
        else:
            self.summary.fragment_duration = struct.unpack(">I", payload[4:8])[0]

    def parse_tkhd(self, payload: bytes, parent: bytes) -> None:
        if self.current_track is None:
            return
        version, _ = self.full_box_header(payload, 4)
        id_offset, dims_offset = (20, 88) if version == 1 else (12, 76)
        if len(payload) < dims_offset + 8:
            raise IsoBmffMalformed("tkhd short")
        self.current_track.track_id = struct.unpack(">I", payload[id_offset:id_offset + 4])[0]
        width, height = struct.unpack(">II", payload[dims_offset:dims_offset + 8])
        self.current_track.width, self.current_track.height = (width >> 16) or None, (height >> 16) or None

    def parse_mdhd(self, payload: bytes, parent: bytes) -> None:
        if self.current_track is None:
            return
        version, _ = self.full_box_header(payload, 4)
        offset = 20 if version == 1 else 12
        duration_format = ">Q" if version == 1 else ">I"
        if len(payload) < offset + 4 + struct.calcsize(duration_format):
            raise IsoBmffMalformed("mdhd short")
        self.current_track.timescale = struct.unpack(">I", payload[offset:offset + 4])[0] or None
        duration = struct.unpack(duration_format, payload[offset + 4:offset + 4 + struct.calcsize(duration_format)])[0]
        self.current_track.media_duration = None if duration in (0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF) else duration

    def parse_stsd(self, payload: bytes, parent: bytes) -> None:
        if self.current_track is not None and self.current_track.handler == b"soun":
            self.current_track.sample_entry = parse_audio_sample_entry(payload)

    def parse_stts(self, payload: bytes, parent: bytes) -> None:
        if self.current_track is not None:
            self.current_track.stts_samples, self.current_track.stts_ticks = parse_stts(payload)

    def parse_stsz(self, payload: bytes, parent: bytes) -> None:
        if self.current_track is not None:
            self.current_track.stsz_samples = max(self.current_track.stsz_samples or 0, parse_stsz_count(payload))

    def parse_stz2(self, payload: bytes, parent: bytes) -> None:
        # The compact size table declares the same sample count; the larger of the two counts.
        if self.current_track is not None:
            self.current_track.stsz_samples = max(self.current_track.stsz_samples or 0, parse_stz2_count(payload))

    def parse_hdlr(self, payload: bytes, parent: bytes) -> None:
        if self.current_track is None or parent != b"mdia":
            return
        if len(payload) < 12:
            raise IsoBmffMalformed("hdlr short")
        self.current_track.handler = payload[8:12]

    def parse_trex(self, payload: bytes, parent: bytes) -> None:
        if len(payload) < 24:
            raise IsoBmffMalformed("trex short")
        track_id, _description, default_duration = struct.unpack(">III", payload[4:16])
        self.summary.trex_default_duration[track_id] = default_duration

    def parse_tfhd(self, payload: bytes, parent: bytes) -> None:
        _, flags = self.full_box_header(payload, 8)
        track_id = struct.unpack(">I", payload[4:8])[0]
        offset = 8
        offset += 8 if flags & 0x01 else 0   # base_data_offset
        offset += 4 if flags & 0x02 else 0   # sample_description_index
        default_duration = None
        if flags & 0x08:
            if len(payload) < offset + 4:
                raise IsoBmffMalformed("tfhd short")
            default_duration = struct.unpack(">I", payload[offset:offset + 4])[0]
        self.current_fragment_track = track_id
        self.current_fragment_default = default_duration

    def parse_trun(self, payload: bytes, parent: bytes) -> None:
        if self.current_fragment_track is None:
            return
        _, flags = self.full_box_header(payload, 8)
        sample_count = struct.unpack(">I", payload[4:8])[0]
        self.summary.trun_samples += sample_count
        if self.summary.trun_samples > MAX_TRUN_SAMPLES:
            raise IsoBmffMalformed("too many fragment samples")
        offset = 8 + (4 if flags & 0x01 else 0) + (4 if flags & 0x04 else 0)
        entry_size = 4 * sum(1 for bit in (0x100, 0x200, 0x400, 0x800) if flags & bit)
        track_id = self.current_fragment_track
        if flags & 0x100:
            if len(payload) < offset + sample_count * entry_size:
                raise IsoBmffMalformed("trun short")
            total = 0
            for index in range(sample_count):
                start = offset + index * entry_size
                total += struct.unpack(">I", payload[start:start + 4])[0]
        else:
            default = self.current_fragment_default
            if default is None:
                default = self.summary.trex_default_duration.get(track_id, 0)
            total = default * sample_count
        ticks = self.summary.fragment_ticks_by_track
        ticks[track_id] = ticks.get(track_id, 0) + total
        counts = self.summary.fragment_samples_by_track
        counts[track_id] = counts.get(track_id, 0) + sample_count


def summarize_isobmff(handle: BinaryIO, file_size: int, sample_tables: bool = False) -> IsoBmffSummary:
    """Walk the whole file (with `sample_tables`, also each track's `stbl`). Raises IsoBmffMalformed
    on any bound or consistency failure."""
    walker = BoxWalker(handle, file_size, sample_tables)
    walker.walk(0, file_size, 0, b"")
    return walker.summary
