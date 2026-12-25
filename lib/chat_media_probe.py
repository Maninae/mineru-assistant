"""Header-only probes of untrusted media through Apple's own parsers, plus the photo size limits.

- `probe_pixel_dimensions(path)`: `/usr/bin/sips -g pixelWidth -g pixelHeight <path>`.
  It reads the header only (measured 0.01 s and ~12 MB RSS on a 20000x20000 PNG, GIF and
  HEIC), so it runs BEFORE any decode. It reports the canvas sips would decode (a GIF
  frame larger than its logical screen is clipped to the screen), and covers HEIC, whose
  size this module cannot parse itself.
- `probe_audio_duration(path)`: `/usr/bin/afinfo <path>`'s `estimated duration`, which
  AudioToolbox derives from the packets, not from the `mvhd` header an attacker can
  patch (a 600 s file with mvhd set to 5 s still reports 600). Works on fragmented MP4.
- Both: fixed argv (only our own `.tmp/` path), stdin closed, stderr discarded, a
  timeout, and the output is parsed, never logged (it echoes the path).
- `photo_dimensions_allowed(width, height)`: the decode-size gate (limits below).

Python 3.9, stdlib only.
"""

import math
import re
# Bound by name so a test that patches `subprocess.run` for the sips CONVERSION does not also fake the probes.
from subprocess import DEVNULL, PIPE, TimeoutExpired, run as run_subprocess
from pathlib import Path
from typing import Optional, Tuple

SIPS_BINARY = "/usr/bin/sips"
AFINFO_BINARY = "/usr/bin/afinfo"
PROBE_TIMEOUT_SECONDS = 10

# Decode-size gate, applied before sips decodes anything and to every JPEG we keep.
# Derivation: the largest phone originals are a 48 MP iPhone HEIC (8064 x 6048 = 48.8 MP) and
# iPhone panoramas (up to ~63 MP, long edge under 16384); the web client already downsizes to
# 2560 px when it can decode the file. sips needs about 8 bytes per pixel to decode (measured
# 3.2 GB for 400 MP of GIF), so 64 MP bounds one conversion at about 512 MB.
PHOTO_MAX_LONG_EDGE = 16384
PHOTO_MAX_PIXELS = 64 * 1000 * 1000
# Long edge of any photo the store keeps from an upload: bigger inputs are resampled by sips -Z.
PHOTO_STORED_MAX_EDGE = 4096

SIPS_DIMENSION_LINE = re.compile(r"^\s*pixel(Width|Height):\s*([0-9]{1,9})\s*$", re.MULTILINE)
AFINFO_DURATION_LINE = re.compile(r"^estimated duration:\s*([0-9]{1,9}(?:\.[0-9]{1,9})?)\s*sec\s*$", re.MULTILINE)


def photo_dimensions_allowed(width: Optional[int], height: Optional[int]) -> bool:
    """True only for known, non-zero dimensions inside the long-edge and total-pixel limits."""
    if not width or not height:
        return False
    return max(width, height) <= PHOTO_MAX_LONG_EDGE and width * height <= PHOTO_MAX_PIXELS


def run_probe(argv) -> Optional[str]:
    """The probe's stdout as text, or None when it failed, timed out or is unavailable."""
    try:
        completed = run_subprocess(argv, stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL,
                                   timeout=PROBE_TIMEOUT_SECONDS, check=False)
    except (TimeoutExpired, OSError):
        return None
    if completed.returncode != 0:
        return None
    return (completed.stdout or b"").decode("utf-8", "replace")


def probe_pixel_dimensions(path: Path) -> Tuple[Optional[int], Optional[int]]:
    """(width, height) as sips reads them from the header, or (None, None)."""
    output = run_probe([SIPS_BINARY, "-g", "pixelWidth", "-g", "pixelHeight", str(path)])
    if output is None:
        return None, None
    found = {name: int(value) for name, value in SIPS_DIMENSION_LINE.findall(output)}
    return found.get("Width") or None, found.get("Height") or None


def probe_audio_duration(path: Path) -> Optional[float]:
    """Seconds of audio as AudioToolbox estimates them from the packets, or None."""
    output = run_probe([AFINFO_BINARY, str(path)])
    if output is None:
        return None
    match = AFINFO_DURATION_LINE.search(output)
    if match is None:
        return None
    seconds = float(match.group(1))
    return seconds if math.isfinite(seconds) and seconds > 0 else None
