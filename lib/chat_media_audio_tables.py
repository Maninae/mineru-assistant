"""Audio sample-table parsing for ISO-BMFF voice notes: what the DECODER will actually play.

The ISO-BMFF walker (`lib/chat_media_isobmff.py`) hands these functions the payload of
`stsd`, `stts`, `stsz` and `stz2` boxes (after the 8/16-byte box header). They answer:

  - `parse_audio_sample_entry(stsd)`: the first sample entry's codec fourcc (`mp4a`,
    `Opus`, ...), its 16.16 sample-rate field, and for `mp4a` the AudioSpecificConfig
    from `esds` (object type, sampling rate, frame length). The decoder configures itself
    from the AudioSpecificConfig, so its rate is the one that decides how long the
    decoded audio is; the sample-entry field is only a fallback.
  - `parse_stts(stts)`: (sample count, total ticks) summed over every entry.
  - `parse_stsz_count(stsz)` / `parse_stz2_count(stz2)`: the sample count the size table
    declares (`stz2` is the compact form with 4-, 8- or 16-bit entries).

Every read is bounds-checked; a short or inconsistent payload raises `IsoBmffMalformed`
(the caller treats that as "not an MP4 audio file"). Python 3.9, stdlib only.
"""

import struct
from typing import NamedTuple, Optional, Tuple


class IsoBmffMalformed(Exception):
    """The box tree is truncated, inconsistent, or exceeds a walk bound."""


# ISO/IEC 14496-3 samplingFrequencyIndex 0..12 (13, 14 reserved; 15 = explicit 24-bit rate).
AAC_SAMPLING_FREQUENCIES = (96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350)
AAC_EXPLICIT_FREQUENCY_INDEX = 15
AAC_ESCAPE_OBJECT_TYPE = 31
# Object types whose GASpecificConfig carries the frameLengthFlag (1024 vs 960 samples per frame).
AAC_GA_OBJECT_TYPES = frozenset({1, 2, 3, 4, 6, 7, 17, 19, 20, 21, 22, 23})
ES_DESCRIPTOR_TAG, DECODER_CONFIG_TAG, DECODER_SPECIFIC_INFO_TAG = 3, 4, 5
# Sound sample entry: 8 reserved/data-reference bytes + 20 bytes of v0 audio fields; v1 adds 16, v2 adds 36.
AUDIO_ENTRY_FIXED_BYTES = {0: 28, 1: 44, 2: 64}


class AudioSampleEntry(NamedTuple):
    """The first sample entry of an audio track (`None` fields were absent or unparseable)."""

    codec: bytes
    entry_sample_rate: Optional[int]
    aac_object_type: Optional[int]
    aac_sample_rate: Optional[int]
    aac_frame_length: Optional[int]


class BitReader:
    """MSB-first bit reader over a bytes object; reading past the end raises IsoBmffMalformed."""

    def __init__(self, data: bytes) -> None:
        self.data, self.position = data, 0

    def read(self, count: int) -> int:
        if self.position + count > len(self.data) * 8:
            raise IsoBmffMalformed("AudioSpecificConfig short")
        value = 0
        for _ in range(count):
            byte = self.data[self.position // 8]
            value = (value << 1) | ((byte >> (7 - self.position % 8)) & 1)
            self.position += 1
        return value


def parse_audio_specific_config(config: bytes) -> Tuple[int, Optional[int], int]:
    """(object type, sampling rate or None, samples per frame) from an AAC AudioSpecificConfig."""
    bits = BitReader(config)
    object_type = bits.read(5)
    if object_type == AAC_ESCAPE_OBJECT_TYPE:
        object_type = 32 + bits.read(6)
    frequency_index = bits.read(4)
    if frequency_index == AAC_EXPLICIT_FREQUENCY_INDEX:
        sample_rate: Optional[int] = bits.read(24) or None
    elif frequency_index < len(AAC_SAMPLING_FREQUENCIES):
        sample_rate = AAC_SAMPLING_FREQUENCIES[frequency_index]
    else:
        sample_rate = None
    frame_length = 1024
    if object_type in AAC_GA_OBJECT_TYPES:
        bits.read(4)   # channelConfiguration
        frame_length = 960 if bits.read(1) else 1024
    return object_type, sample_rate, frame_length


def read_descriptor_header(data: bytes, offset: int) -> Tuple[int, int, int]:
    """(tag, payload start, payload end) of the MPEG-4 descriptor at `offset`."""
    if offset >= len(data):
        raise IsoBmffMalformed("descriptor past the end")
    tag, length, cursor = data[offset], 0, offset + 1
    for _ in range(4):   # the length is 1-4 bytes, 7 bits each, high bit = "more"
        if cursor >= len(data):
            raise IsoBmffMalformed("descriptor length short")
        byte = data[cursor]
        cursor += 1
        length = (length << 7) | (byte & 0x7F)
        if not byte & 0x80:
            break
    if cursor + length > len(data):
        raise IsoBmffMalformed("descriptor longer than its box")
    return tag, cursor, cursor + length


def find_decoder_specific_info(esds_payload: bytes) -> Optional[bytes]:
    """The DecoderSpecificInfo (the AudioSpecificConfig) inside an `esds` payload, or None."""
    tag, start, end = read_descriptor_header(esds_payload, 4)   # skip the full-box header
    if tag != ES_DESCRIPTOR_TAG or end - start < 3:
        return None
    flags, cursor = esds_payload[start + 2], start + 3
    cursor += 2 if flags & 0x80 else 0                                            # dependsOn_ES_ID
    if flags & 0x40:                                                              # URL
        if cursor >= end:
            raise IsoBmffMalformed("esds url short")
        cursor += 1 + esds_payload[cursor]
    cursor += 2 if flags & 0x20 else 0                                            # OCR_ES_ID
    tag, start, end = read_descriptor_header(esds_payload, cursor)
    if tag != DECODER_CONFIG_TAG or end - start < 13:
        return None
    tag, start, end = read_descriptor_header(esds_payload, start + 13)
    if tag != DECODER_SPECIFIC_INFO_TAG:
        return None
    return esds_payload[start:end]


def find_child_box(data: bytes, start: int, wanted: bytes) -> Optional[bytes]:
    """Payload of the first `wanted` box among the boxes packed in data[start:], or None."""
    offset = start
    while offset + 8 <= len(data):
        size, box_type = struct.unpack(">I4s", data[offset:offset + 8])
        if size < 8 or offset + size > len(data):
            return None
        if box_type == wanted:
            return data[offset + 8:offset + size]
        offset += size
    return None


def parse_audio_sample_entry(stsd_payload: bytes) -> Optional[AudioSampleEntry]:
    """The first sample entry of an `stsd` box, or None when there is none."""
    if len(stsd_payload) < 8:
        raise IsoBmffMalformed("stsd short")
    if struct.unpack(">I", stsd_payload[4:8])[0] == 0 or len(stsd_payload) < 16:
        return None
    entry_size, codec = struct.unpack(">I4s", stsd_payload[8:16])
    if entry_size < 8 or 8 + entry_size > len(stsd_payload):
        raise IsoBmffMalformed("stsd entry out of bounds")
    entry = stsd_payload[16:8 + entry_size]   # after the entry's own 8-byte header
    if len(entry) < AUDIO_ENTRY_FIXED_BYTES[0]:
        return AudioSampleEntry(codec, None, None, None, None)
    version = struct.unpack(">H", entry[8:10])[0]
    fixed = AUDIO_ENTRY_FIXED_BYTES.get(version)
    entry_rate = struct.unpack(">I", entry[24:28])[0] >> 16 if version in (0, 1) else None
    object_type = aac_rate = frame_length = None
    if codec == b"mp4a" and fixed is not None and len(entry) >= fixed:
        esds = find_child_box(entry, fixed, b"esds")
        config = find_decoder_specific_info(esds) if esds is not None else None
        if config:
            object_type, aac_rate, frame_length = parse_audio_specific_config(config)
    return AudioSampleEntry(codec, entry_rate or None, object_type, aac_rate, frame_length)


def parse_stts(stts_payload: bytes) -> Tuple[int, int]:
    """(total sample count, total ticks) over every time-to-sample entry."""
    if len(stts_payload) < 8:
        raise IsoBmffMalformed("stts short")
    entry_count = struct.unpack(">I", stts_payload[4:8])[0]
    if len(stts_payload) < 8 + entry_count * 8:
        raise IsoBmffMalformed("stts entries short")
    samples = ticks = 0
    for count, delta in struct.iter_unpack(">II", stts_payload[8:8 + entry_count * 8]):
        samples += count
        ticks += count * delta
    return samples, ticks


def parse_stsz_count(stsz_payload: bytes) -> int:
    """The sample count an `stsz` box declares (its size table, if any, is not needed)."""
    if len(stsz_payload) < 12:
        raise IsoBmffMalformed("stsz short")
    sample_size, sample_count = struct.unpack(">II", stsz_payload[4:12])
    if sample_size == 0 and len(stsz_payload) < 12 + 4 * sample_count:
        raise IsoBmffMalformed("stsz table short")
    return sample_count


STZ2_FIELD_SIZES = (4, 8, 16)


def parse_stz2_count(stz2_payload: bytes) -> int:
    """The sample count a compact `stz2` box declares; its table must be as long as that count needs."""
    if len(stz2_payload) < 12:
        raise IsoBmffMalformed("stz2 short")
    field_size = stz2_payload[7]
    sample_count = struct.unpack(">I", stz2_payload[8:12])[0]
    if field_size not in STZ2_FIELD_SIZES:
        raise IsoBmffMalformed("stz2 field size")
    if len(stz2_payload) < 12 + (sample_count * field_size + 7) // 8:
        raise IsoBmffMalformed("stz2 table short")
    return sample_count
