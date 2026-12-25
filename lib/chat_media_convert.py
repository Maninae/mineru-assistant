"""Photo normalization for web chat uploads: anything that is not JPEG becomes JPEG via `/usr/bin/sips`.

- Fixed argv (`sips -s format jpeg -s formatOptions 85 [-Z <max_edge>] <in> --out <out>`),
  both paths inside the media `.tmp/` dir and named by us, so no request text reaches it.
  `-Z` resamples so the long edge is at most `max_edge`; it also UPSCALES, so callers pass
  it only for an input that is larger.
- Callers bound the input's pixel dimensions first (`lib/chat_media_probe.py`): sips
  decodes the whole canvas into memory.
- One sips at a time per process (`SIPS_LOCK`), 30 s timeout, stdin closed,
  output discarded (sips echoes paths, never logged).
- The output is re-sniffed by the caller (it must be a JPEG); here only the
  process outcome is judged.

Python 3.9, stdlib only.
"""

import os
import subprocess
import threading
from pathlib import Path
from typing import Optional

SIPS_BINARY = "/usr/bin/sips"
SIPS_TIMEOUT_SECONDS = 30
JPEG_QUALITY = "85"
SIPS_LOCK = threading.Lock()
# A second upload waits for the first conversion; longer than this is a refusal, not a hang.
SIPS_LOCK_WAIT_SECONDS = SIPS_TIMEOUT_SECONDS + 15


class ConversionFailed(Exception):
    """sips failed, timed out, was busy, or wrote nothing; the message is a short machine reason."""


def convert_to_jpeg(input_path: Path, output_path: Path, max_edge: Optional[int] = None) -> None:
    """Write `output_path` as a JPEG of `input_path` (long edge cut to `max_edge` when given); raises ConversionFailed."""
    argv = [SIPS_BINARY, "-s", "format", "jpeg", "-s", "formatOptions", JPEG_QUALITY]
    if max_edge is not None:
        argv += ["-Z", str(int(max_edge))]
    argv += [str(input_path), "--out", str(output_path)]
    if not SIPS_LOCK.acquire(timeout=SIPS_LOCK_WAIT_SECONDS):
        raise ConversionFailed("convert_busy")
    try:
        completed = subprocess.run(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=SIPS_TIMEOUT_SECONDS, check=False,
        )
    except subprocess.TimeoutExpired:
        raise ConversionFailed("convert_timeout")
    except OSError:
        raise ConversionFailed("convert_unavailable")
    finally:
        SIPS_LOCK.release()
    if completed.returncode != 0:
        raise ConversionFailed("convert_failed")
    try:
        if not os.path.isfile(output_path) or os.path.islink(output_path) or os.path.getsize(output_path) == 0:
            raise ConversionFailed("convert_failed")
    except OSError:
        raise ConversionFailed("convert_failed")
