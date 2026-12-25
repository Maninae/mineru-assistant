"""Retention for the web chat media store (contract section 7): one pass, called by the web app's thread.

Rules, each counted in the returned dict:
  - `tmp`: entries in `.tmp/` older than 1 h (an upload in flight is younger than its 600 s deadline).
  - `pending`: uploads never sent, older than 2 h.
  - `expired`: sent uploads and outbound items older than 30 days.
  - `over_budget`: while the store's content (pending included) exceeds 2 GiB, sent/outbound items, oldest first.
  - `orphans`: content files with no valid sidecar, and invalid sidecars, older than 1 h.
Removing an item is content first, then sidecar (a sidecar means "content complete").

Only names this store writes are touched (`<24 hex><ext>`, `<24 hex>.meta.json`); symlinks are
unlinked (the link, never its target); directories and foreign names are left alone.

Python 3.9, stdlib only.
"""

import os
import re
import stat
from pathlib import Path
from typing import Dict, List, Tuple

from lib.chat_media_sidecar import (
    SIDECAR_SUFFIX, TEMP_DIRNAME, content_path, media_dir_of, read_sidecar, sidecar_path,
)

HOUR = 3600.0
TEMP_MAX_AGE_SECONDS = 1 * HOUR
PENDING_MAX_AGE_SECONDS = 2 * HOUR
ORPHAN_MAX_AGE_SECONDS = 1 * HOUR
SENT_MAX_AGE_SECONDS = 30 * 24 * HOUR
STORE_BUDGET_BYTES = 2 * 1024 * 1024 * 1024
STORE_NAME_PATTERN = re.compile(r"([0-9a-f]{24})(\.meta\.json|\.[a-z0-9]{2,5})")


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


def sweep_media(chat_dir: Path, now: float) -> Dict[str, int]:
    """One retention pass (rules in the module docstring); a missing store is a no-op."""
    counts = {"tmp": 0, "pending": 0, "expired": 0, "over_budget": 0, "orphans": 0}
    chat_dir = Path(chat_dir)
    media_dir = media_dir_of(chat_dir)
    try:
        info = os.lstat(str(media_dir))
    except FileNotFoundError:
        return counts
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return counts
    counts["tmp"] = sweep_temp_dir(media_dir / TEMP_DIRNAME, now)
    groups, _ = scan_store(media_dir)
    kept: List[Tuple[float, int, Dict]] = []
    pending_bytes = 0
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
        if sidecar["state"] == "pending":
            if age > PENDING_MAX_AGE_SECONDS:
                remove_item(chat_dir, sidecar)
                counts["pending"] += 1
            else:
                pending_bytes += files[expected_content].st_size
            continue
        if age > SENT_MAX_AGE_SECONDS:
            remove_item(chat_dir, sidecar)
            counts["expired"] += 1
            continue
        kept.append((sidecar["created"], files[expected_content].st_size, sidecar))
    total = pending_bytes + sum(size for _, size, _ in kept)
    for _, size, sidecar in sorted(kept, key=lambda item: item[0]):
        if total <= STORE_BUDGET_BYTES:
            break
        remove_item(chat_dir, sidecar)
        total -= size
        counts["over_budget"] += 1
    return counts
