"""Voice notes for the web chat media store: ISO-BMFF audio, no video, at most 180 s.

The length is decided from what a decoder will actually play, never from one header:
  - The box tree must walk cleanly to a `moov` with tracks (no brand fallback, so a file
    with junk appended is `not_mp4_audio`). A `vide` track is `voice_has_video`; no
    `soun` track is `voice_no_audio`; a sound track whose codec is not AAC (`mp4a`) or
    Opus is `not_mp4_audio`; no samples at all is `no_duration`.
  - Per sound track, the LARGEST of:
      * sample-table time: (`stts` ticks + fragment `trun` ticks) / the timescale, which
        is the `mdhd` one for AAC and always OPUS_TIMESCALE for Opus (Opus in MP4 runs at
        48 kHz, so a larger `mdhd` timescale cannot shrink the time);
      * sample-count floor: samples x frame length / sample rate, with the count the
        larger of `stts` and `stsz` / `stz2` (plus fragment samples) and, for AAC, the frame length
        and rate from the esds AudioSpecificConfig the decoder configures itself from
        (Opus: 2.5 ms, its shortest frame). A decoder plays every packet, so shrinking
        the `stts` deltas cannot shorten this;
    and over the file, the byte-rate floor: file bytes at VOICE_MAX_PLAUSIBLE_BITRATE.
    The client's `duration` hint joins the max (it can only refuse).
  - `int(duration) <= VOICE_MAX_DURATION_SECONDS` (180, Landline's rule); longer is
    `too_long`. The stored `duration_s` is that largest value.
  - Header durations (`mvhd`, `mehd`, `mdhd`) and `afinfo` are not consulted: Chromium
    writes an `mdhd` duration in the wrong timescale, and afinfo's estimate for Opus in
    MP4 is random (627,399-1,121,628 s on a 5 s recording).
  - This rule is a courtesy, not the enforced bound: Landline bounds what whisper
    decodes on its side. It keeps honest notes flowing and refuses files whose tables
    contradict their own sample count or size.

Python 3.9, stdlib only.
"""

import math
from pathlib import Path
from typing import Optional

from lib.chat_media_isobmff import (IsoBmffMalformed, IsoBmffSummary, TrackInfo, read_ftyp_brands,
                                    summarize_isobmff)
from lib.chat_media_types import MediaRejected, SniffResult

VOICE_MAX_DURATION_SECONDS = 180
# Above every honest recorder measured (WebKit AAC 156 kbit/s, Chromium Opus 131 kbit/s); 180 s at this rate is 7.2 MB.
VOICE_MAX_PLAUSIBLE_BITRATE = 320000
OPUS_SHORTEST_FRAME_SECONDS = 0.0025
OPUS_TIMESCALE = 48000
AAC_DEFAULT_FRAME_LENGTH = 1024
VOICE_CODECS = frozenset({b"mp4a", b"Opus"})


def positive_finite(value: Optional[float]) -> Optional[float]:
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def track_sample_count(track: TrackInfo, summary: IsoBmffSummary) -> int:
    """Samples the decoder will be handed: the larger table count plus every fragment's samples."""
    table = max(track.stts_samples or 0, track.stsz_samples or 0)
    return table + summary.fragment_samples_by_track.get(track.track_id, 0)


def track_seconds(track: TrackInfo, summary: IsoBmffSummary) -> float:
    """The larger of the sample-table time and the sample-count floor for one sound track."""
    entry = track.sample_entry
    samples = track_sample_count(track, summary)
    timescale = OPUS_TIMESCALE if entry.codec == b"Opus" else track.timescale
    table_seconds = 0.0
    if timescale:
        ticks = (track.stts_ticks or 0) + summary.fragment_ticks_by_track.get(track.track_id, 0)
        table_seconds = ticks / float(timescale)
    if entry.codec == b"Opus":
        floor_seconds = samples * OPUS_SHORTEST_FRAME_SECONDS
    else:
        rate = entry.aac_sample_rate or entry.entry_sample_rate or track.timescale
        frame_length = entry.aac_frame_length or AAC_DEFAULT_FRAME_LENGTH
        floor_seconds = samples * frame_length / float(rate) if rate else 0.0
    return max(table_seconds, floor_seconds)


def voice_duration_seconds(summary: IsoBmffSummary, file_size: int) -> float:
    """Seconds of audio by the rule in the module docstring; raises MediaRejected."""
    sound_tracks = [track for track in summary.tracks if track.handler == b"soun"]
    if any(track.sample_entry is None or track.sample_entry.codec not in VOICE_CODECS for track in sound_tracks):
        raise MediaRejected("not_mp4_audio")
    if not any(track_sample_count(track, summary) for track in sound_tracks):
        raise MediaRejected("no_duration")
    byte_floor_seconds = file_size * 8 / float(VOICE_MAX_PLAUSIBLE_BITRATE)
    return max([byte_floor_seconds] + [track_seconds(track, summary) for track in sound_tracks])


def sniff_voice(path: Path, size: int, duration_hint: Optional[float]) -> SniffResult:
    """An uploaded voice note (rules in the module docstring); raises MediaRejected."""
    with open(path, "rb") as handle:
        if read_ftyp_brands(handle, size) is None:
            raise MediaRejected("not_mp4_audio")
        try:
            summary = summarize_isobmff(handle, size, sample_tables=True)
        except IsoBmffMalformed:
            raise MediaRejected("not_mp4_audio")
    if not summary.saw_moov or not summary.tracks:
        raise MediaRejected("not_mp4_audio")
    if b"vide" in summary.handler_types:
        raise MediaRejected("voice_has_video")
    if b"soun" not in summary.handler_types:
        raise MediaRejected("voice_no_audio")
    duration = voice_duration_seconds(summary, size)
    hint = positive_finite(duration_hint)
    if hint is not None:
        duration = max(duration, hint)
    if int(duration) > VOICE_MAX_DURATION_SECONDS:
        raise MediaRejected("too_long")
    return SniffResult("voice", "audio/mp4", ".m4a", "isobmff", duration_s=round(duration, 3))
