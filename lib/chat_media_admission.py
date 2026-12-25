"""Upload-time room check for the web chat media store: may `incoming_bytes` more be stored now?

`admit_upload(chat_dir, incoming_bytes, now, pending_budget, store_ceiling)` returns None when
there is room, else a short reason the upload route turns into a 507:
  - "pending_full": never-sent uploads would exceed `pending_budget` (1 GiB) with this one,
    even after the oldest pending uploads past PENDING_GRACE_SECONDS (10 min) were removed
    to make room (audit r2 n9: abandoned chips used to block every upload, voice notes
    included, for up to 2 hours);
  - "store_full": everything in the store (protected items included) would exceed
    `store_ceiling` (8 GiB) with this one (audit r2 n10: a daemon that stops fetching
    used to let protected media grow without limit).
One scan of the store per call (5,000 items measured 0.17 s). Reclaiming re-reads each
sidecar under SIDECAR_LOCK (`remove_if_still_pending`), so a concurrent send wins. A store
that does not exist yet is empty; one that cannot be listed is "store_full" (fail closed). The limits are arguments, so the
caller's module constants stay the one place they are tuned.

Python 3.9, stdlib only.
"""

from pathlib import Path
from typing import List, Optional, Tuple

from lib.chat_media_sidecar import SIDECAR_SUFFIX, media_dir_of, read_sidecar
from lib.chat_media_sweep import PENDING_GRACE_SECONDS, PENDING_MAX_AGE_SECONDS, remove_if_still_pending, scan_store


class StoreUsage:
    """Bytes in the store, and the pending uploads that could be reclaimed (oldest first)."""

    def __init__(self) -> None:
        self.pending_bytes = 0
        self.total_bytes = 0
        self.reclaimable: List[Tuple[float, int, str]] = []   # (created, size, media_id)


def measure_store(chat_dir: Path, now: float) -> StoreUsage:
    """One pass over the store's sidecars (raises OSError when it cannot be listed)."""
    usage = StoreUsage()
    try:
        groups, _ = scan_store(media_dir_of(Path(chat_dir)))
    except FileNotFoundError:
        return usage   # no store yet: the first upload creates it
    for media_id, files in groups.items():
        if SIDECAR_SUFFIX not in files:
            continue
        sidecar = read_sidecar(chat_dir, media_id)
        if sidecar is None:
            continue
        usage.total_bytes += sidecar["size"]
        if sidecar["state"] != "pending":
            continue
        age = now - sidecar["created"]
        if age > PENDING_MAX_AGE_SECONDS:
            continue   # expired; the next sweep removes it, and it is not counted against the ceiling
        usage.pending_bytes += sidecar["size"]
        if age > PENDING_GRACE_SECONDS:
            usage.reclaimable.append((sidecar["created"], sidecar["size"], media_id))
    usage.reclaimable.sort()
    return usage


def admit_upload(chat_dir: Path, incoming_bytes: int, now: float, pending_budget: int,
                 store_ceiling: int) -> Optional[str]:
    """None when `incoming_bytes` fits, else "pending_full" or "store_full" (rules in the module docstring)."""
    try:
        usage = measure_store(chat_dir, now)
    except OSError:
        return "store_full"
    for _, size, media_id in usage.reclaimable:
        if usage.pending_bytes + incoming_bytes <= pending_budget:
            break
        if remove_if_still_pending(chat_dir, media_id):
            usage.pending_bytes -= size
            usage.total_bytes -= size
    if usage.pending_bytes + incoming_bytes > pending_budget:
        return "pending_full"
    if usage.total_bytes + incoming_bytes > store_ceiling:
        return "store_full"
    return None
