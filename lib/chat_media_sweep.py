"""Retention for the web chat media store (app/CLAUDE.md contract #20, Retention): one pass, called by the web app's thread.

Rules, each counted in the returned dict:
  - `tmp`: entries in `.tmp/` older than 1 h (an upload in flight is younger than its 600 s deadline).
  - `pending`: uploads never sent, older than 2 h.
  - `expired`: sent uploads, outbound and mirror items older than 30 days (`mirror`, the
    daemon's copies of Telegram photos, is always `sent` and counts with outbound everywhere).
  - `over_budget`: two separate budgets. While pending uploads exceed PENDING_BUDGET_BYTES
    (1 GiB), the oldest pending ones past their grace; while sent and outbound content
    exceeds STORE_BUDGET_BYTES (2 GiB), the oldest evictable sent/outbound items. Pending
    bytes never count against the sent budget, so an unsent upload cannot push delivered
    history out.
  - `orphans`: content files with no valid sidecar, and invalid sidecars, older than 1 h.
  - `protection_lapsed`: sent items that were protected only by a waiting spool file and
    whose sidecar was last written over PROTECTED_MAX_SECONDS (24 h) ago; they become
    evictable again. The retention thread logs this count as a warning.
Never evicted for budget: a sent item whose `client_msg_id` still has a
spool file in `<chat_dir>/inbound/` (the daemon has not fetched it; an unreadable
`inbound/` protects every sent item), for at most 24 h; any sent/outbound item whose
sidecar was written less than YOUNG_ITEM_SECONDS ago; a pending upload younger than
PENDING_GRACE_SECONDS. So the store can sit above budget for a while, bounded: the upload
route refuses new bytes past the pending budget and past STORE_HARD_CEILING_BYTES
(`lib/chat_media_admission.py`).
Removing an item is content first, then sidecar (a sidecar means "content complete"); a
pending item is re-read under SIDECAR_LOCK first, so a send marking it `sent` wins.

Only names this store writes are touched (`<24 hex><ext>`, `<24 hex>.meta.json`); symlinks are
unlinked (the link, never its target); directories and foreign names are left alone.

Python 3.9, stdlib only.
"""

import os
import re
import stat
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple

from lib.chat_media_sidecar import (
    CLIENT_MSG_ID_PATTERN, SIDECAR_LOCK, SIDECAR_SUFFIX, TEMP_DIRNAME, content_path, media_dir_of, read_sidecar,
    sidecar_path,
)

HOUR = 3600.0
TEMP_MAX_AGE_SECONDS = 1 * HOUR
PENDING_MAX_AGE_SECONDS = 2 * HOUR
ORPHAN_MAX_AGE_SECONDS = 1 * HOUR
SENT_MAX_AGE_SECONDS = 30 * 24 * HOUR
STORE_BUDGET_BYTES = 2 * 1024 * 1024 * 1024
# Never-sent uploads: their own ceiling inside the store budget (the upload route refuses past it).
PENDING_BUDGET_BYTES = 1024 * 1024 * 1024
# A sent item this fresh may still be on its way into a spool file; the daemon fetches well inside this.
YOUNG_ITEM_SECONDS = 1 * HOUR
# A pending upload this fresh is probably about to be sent (the owner is still typing the caption).
PENDING_GRACE_SECONDS = 10 * 60.0
# A waiting spool file protects its media this long at most (the daemon fetches within seconds when it runs).
PROTECTED_MAX_SECONDS = 24 * HOUR
# Upload-time ceiling on everything in the store, protected items included (n10).
STORE_HARD_CEILING_BYTES = 8 * 1024 * 1024 * 1024
STORE_NAME_PATTERN = re.compile(r"([0-9a-f]{24})(\.meta\.json|\.[a-z0-9]{2,5})")
INBOUND_DIRNAME = "inbound"
# `<epoch_ms>-<client_msg_id>.json`, the web app's spool name (app/chat_spool.py).
SPOOL_NAME_PATTERN = re.compile(r"[0-9]{1,20}-(.+)\.json")


def unlink_quietly(path: Path) -> bool:
    try:
        os.unlink(str(path))
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def remove_item(chat_dir: Path, sidecar: Dict) -> None:
    unlink_quietly(content_path(chat_dir, sidecar))
    unlink_quietly(sidecar_path(chat_dir, sidecar["media_id"]))


def sweep_temp_dir(temp_dir: Path, now: float) -> int:
    removed = 0
    try:
        entries = list(os.scandir(str(temp_dir)))
    except OSError:
        return 0
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            continue
        if now - info.st_mtime > TEMP_MAX_AGE_SECONDS and unlink_quietly(Path(entry.path)):
            removed += 1
    return removed


def scan_store(media_dir: Path) -> Tuple[Dict[str, Dict[str, os.stat_result]], int]:
    """{media_id: {suffix: lstat}} for store-shaped names, plus how many entries were seen."""
    groups: Dict[str, Dict[str, os.stat_result]] = {}
    seen = 0
    for entry in os.scandir(str(media_dir)):
        seen += 1
        match = STORE_NAME_PATTERN.fullmatch(entry.name)
        if match is None:
            continue
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            continue
        groups.setdefault(match.group(1), {})[match.group(2)] = info
    return groups, seen


def spooled_client_msg_ids(chat_dir: Path) -> Optional[FrozenSet[str]]:
    """client_msg_ids with a file still waiting in `inbound/`; None when it cannot be listed (protect all)."""
    try:
        names = [entry.name for entry in os.scandir(str(Path(chat_dir) / INBOUND_DIRNAME))]
    except FileNotFoundError:
        return frozenset()
    except OSError:
        return None
    found = set()
    for name in names:
        match = SPOOL_NAME_PATTERN.fullmatch(name)
        if match is not None and CLIENT_MSG_ID_PATTERN.fullmatch(match.group(1)):
            found.add(match.group(1))
    return frozenset(found)


def remove_if_still_pending(chat_dir: Path, media_id: str) -> bool:
    """Remove a pending upload unless a send flipped it to `sent` since we read it."""
    with SIDECAR_LOCK:
        current = read_sidecar(chat_dir, media_id)
        if current is None or current["state"] != "pending":
            return False
        remove_item(chat_dir, current)
        return True


def pending_upload_bytes(chat_dir: Path, now: float) -> int:
    """Bytes held by pending uploads younger than the pending TTL (the upload route's ceiling check)."""
    media_dir = media_dir_of(Path(chat_dir))
    try:
        groups, _ = scan_store(media_dir)
    except OSError:
        return 0
    total = 0
    for media_id, files in groups.items():
        if SIDECAR_SUFFIX not in files:
            continue
        sidecar = read_sidecar(chat_dir, media_id)
        if sidecar is not None and sidecar["state"] == "pending" and now - sidecar["created"] <= PENDING_MAX_AGE_SECONDS:
            total += sidecar["size"]
    return total


class BudgetCandidates:
    """What the budget pass may evict, oldest first, and the bytes it counts."""

    def __init__(self) -> None:
        self.pending: List[Tuple[float, int, Dict]] = []
        self.sent: List[Tuple[float, int, Dict]] = []
        self.pending_bytes = 0
        self.sent_bytes = 0


def evict_over_budget(chat_dir: Path, candidates: BudgetCandidates) -> int:
    """The `over_budget` rule from the module docstring; returns how many items went."""
    evicted = 0
    pending = sorted(candidates.pending, key=lambda item: item[0])
    while candidates.pending_bytes > PENDING_BUDGET_BYTES and pending:
        _, size, sidecar = pending.pop(0)
        if remove_if_still_pending(chat_dir, sidecar["media_id"]):
            candidates.pending_bytes -= size
            evicted += 1
    for _, size, sidecar in sorted(candidates.sent, key=lambda item: item[0]):
        if candidates.sent_bytes <= STORE_BUDGET_BYTES:
            break
        remove_item(chat_dir, sidecar)
        candidates.sent_bytes -= size
        evicted += 1
    return evicted


def sweep_media(chat_dir: Path, now: float) -> Dict[str, int]:
    """One retention pass (rules in the module docstring); a missing store is a no-op."""
    counts = {"tmp": 0, "pending": 0, "expired": 0, "over_budget": 0, "orphans": 0, "protection_lapsed": 0}
    chat_dir = Path(chat_dir)
    media_dir = media_dir_of(chat_dir)
    try:
        info = os.lstat(str(media_dir))
    except FileNotFoundError:
        return counts
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return counts
    counts["tmp"] = sweep_temp_dir(media_dir / TEMP_DIRNAME, now)
    spooled_ids = spooled_client_msg_ids(chat_dir)
    groups, _ = scan_store(media_dir)
    candidates = BudgetCandidates()
    for media_id, files in groups.items():
        sidecar = read_sidecar(chat_dir, media_id)
        expected_content = sidecar["ext"] if sidecar is not None else None
        if sidecar is None or expected_content not in files or stat.S_ISLNK(files[expected_content].st_mode):
            newest = max(stat_info.st_mtime for stat_info in files.values())
            if now - newest > ORPHAN_MAX_AGE_SECONDS:
                for suffix in files:
                    if unlink_quietly(media_dir / (media_id + suffix)):
                        counts["orphans"] += 1
            continue
        for suffix in files:   # stray extra content files beside a valid item
            if suffix not in (SIDECAR_SUFFIX, expected_content) and now - files[suffix].st_mtime > ORPHAN_MAX_AGE_SECONDS:
                if unlink_quietly(media_dir / (media_id + suffix)):
                    counts["orphans"] += 1
        age = now - sidecar["created"]
        size = files[expected_content].st_size
        if sidecar["state"] == "pending":
            if age > PENDING_MAX_AGE_SECONDS:
                if remove_if_still_pending(chat_dir, media_id):
                    counts["pending"] += 1
                continue
            candidates.pending_bytes += size
            if age > PENDING_GRACE_SECONDS:
                candidates.pending.append((sidecar["created"], size, sidecar))
            continue
        if age > SENT_MAX_AGE_SECONDS:
            remove_item(chat_dir, sidecar)
            counts["expired"] += 1
            continue
        candidates.sent_bytes += size
        # Last write of the sidecar (mark_sent rewrites it), so a just-sent old upload counts as young.
        sidecar_stat = files.get(SIDECAR_SUFFIX)
        last_written = max(sidecar["created"], sidecar_stat.st_mtime if sidecar_stat is not None else now)
        if now - last_written <= YOUNG_ITEM_SECONDS:
            continue
        waiting_in_spool = spooled_ids is None or sidecar["client_msg_id"] in spooled_ids
        if waiting_in_spool:
            if now - last_written <= PROTECTED_MAX_SECONDS:
                continue
            counts["protection_lapsed"] += 1
        candidates.sent.append((sidecar["created"], size, sidecar))
    counts["over_budget"] = evict_over_budget(chat_dir, candidates)
    return counts
