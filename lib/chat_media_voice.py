"""Voice notes for the web chat media store: ISO-BMFF audio, no video, at most 180 s.

Rules (audit r1 n1; contract section 13):
  - The box tree must walk cleanly to a `moov` with tracks; there is no brand fallback,
    so "no video track" is decided from the real tree (an unwalkable file, e.g. a video
    with junk appended, is `not_mp4_audio`). A `vide` track is `voice_has_video`; no
    `soun` track is `voice_no_audio`.
  - The duration is the LARGEST of: AudioToolbox's packet-based estimate (`afinfo`,
    required: without it `no_duration`), the box durations, and the client's hint. Any
    one source can only make the check stricter, so patching `mvhd` or sending a small
    `duration` cannot sneak a long file through.
  - `int(duration) <= VOICE_MAX_DURATION_SECONDS` (180), the same rule Landline applies;
    longer is `too_long`. The stored `duration_s` is that largest value.

Python 3.9, stdlib only.
"""

import math
from pathlib import Path
from typing import Optional

from lib.chat_media_isobmff import IsoBmffMalformed, read_ftyp_brands, summarize_isobmff
from lib.chat_media_probe import probe_audio_duration
from lib.chat_media_types import MediaRejected, SniffResult

VOICE_MAX_DURATION_SECONDS = 180


def positive_finite(value: Optional[float]) -> Optional[float]:
    if isinstance(value, (int, float)) and math.isfinite(value) and value > 0:
        return float(value)
    return None


def sniff_voice(path: Path, size: int, duration_hint: Optional[float]) -> SniffResult:
    """An uploaded voice note (rules in the module docstring); raises MediaRejected."""
    with open(path, "rb") as handle:
        if read_ftyp_brands(handle, size) is None:
            raise MediaRejected("not_mp4_audio")
        try:
            summary = summarize_isobmff(handle, size)
        except IsoBmffMalformed:
            raise MediaRejected("not_mp4_audio")
    if not summary.saw_moov or not summary.tracks:
        raise MediaRejected("not_mp4_audio")
    if b"vide" in summary.handler_types:
        raise MediaRejected("voice_has_video")
    if b"soun" not in summary.handler_types:
        raise MediaRejected("voice_no_audio")
    decoded_estimate = probe_audio_duration(path)
    if decoded_estimate is None:
        raise MediaRejected("no_duration")
    sources = (decoded_estimate, positive_finite(summary.duration_seconds()), positive_finite(duration_hint))
    duration = max(value for value in sources if value is not None)
    if int(duration) > VOICE_MAX_DURATION_SECONDS:
        raise MediaRejected("too_long")
    return SniffResult("voice", "audio/mp4", ".m4a", "isobmff", duration_s=round(duration, 3))
