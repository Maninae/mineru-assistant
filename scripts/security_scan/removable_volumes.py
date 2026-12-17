"""Keep the scan off removable volumes: decide from path text and symlink text alone.

Python 3.9 compatible (see config.py).

A background job touching a removable or external volume has crashed the window server
on this kind of machine, and a launchd daemon opening one can hang. So nothing on a
removable volume is ever stat'ed, listed, opened, hashed, or code-signed by this job.

`is_on_removable_volume` is the ONE decision every file-touching path uses:
  - `/System/Volumes/Data` is stripped first (it is a firmlink: `/System/Volumes/Data/Volumes/x`
    is the same directory as `/Volumes/x`); other `/System/Volumes/*` volumes are internal.
  - The path is resolved one component at a time with lstat + os.readlink (never realpath);
    `..` pops the RESOLVED prefix, so `link/..` after a link into a volume stays on the volume.
  - The moment the resolved prefix is under `/Volumes`, the answer is True and nothing further
    is touched. A loop, the hop limit, or an lstat error other than "does not exist" also
    answers True ("treat as removable, do not touch").
"""

import errno
import os
import stat
import unicodedata
from pathlib import Path
from typing import List, Optional, Union

REMOVABLE_VOLUME_ROOT = "/Volumes"
SYSTEM_VOLUMES_ROOT = "/System/Volumes"
DATA_FIRMLINK_PREFIX = "/System/Volumes/Data"
DATA_FIRMLINK_KEYS = ["system", "volumes", "data"]
# Roots never touched: removable/external disks, and autofs mount points (network homes and shares).
OFF_LIMITS_ROOT_KEYS = frozenset({"volumes", "home", "network", "net"})
MAX_SYMLINK_HOPS = 40


class RemovableVolumePathError(OSError):
    """Raised instead of touching a path that is, or resolves into, a removable volume."""


def component_key(part: str) -> str:
    """How the filesystem compares a path component: NFC-normalized and case-folded.

    APFS on macOS is case-insensitive and normalization-insensitive, so `/volumes`,
    `/VOLUMES`, and a decomposed spelling all name `/Volumes`. EVERY path comparison in
    this package goes through this function.
    """
    return unicodedata.normalize("NFC", part).casefold()


def component_keys(parts: List[str]) -> List[str]:
    """component_key of each part."""
    return [component_key(part) for part in parts]


def strip_data_firmlink_parts(parts: List[str]) -> List[str]:
    """Components with EVERY leading `/System/Volumes/Data` (any case) removed.

    The firmlink nests: `/System/Volumes/Data/System/Volumes/Data/x` is `/x`, so stripping once
    would leave a volume path looking like an ordinary one.
    """
    while component_keys(parts[:3]) == DATA_FIRMLINK_KEYS:
        parts = parts[3:]
    return parts


def strip_data_firmlink(text: str) -> str:
    """`/System/Volumes/Data/x` (any case) -> `/x`."""
    return "/" + "/".join(strip_data_firmlink_parts([part for part in text.split("/") if part]))


def is_volume_prefix(parts: List[str]) -> bool:
    """True when resolved components are under an off-limits root: /Volumes (removable and external
    disks) or an autofs mount point (/home, /Network, /net), compared case-insensitively, seen
    directly or through the `/System/Volumes/Data` firmlink (stripped here, on resolved parts only).

    Other `/System/Volumes/*` volumes (Preboot, VM, Update, ...) are internal system volumes:
    `/System/Cryptexes/App` resolves into Preboot and holds ordinary Apple daemons.
    """
    parts = strip_data_firmlink_parts(parts)
    return bool(parts) and component_key(parts[0]) in OFF_LIMITS_ROOT_KEYS


def is_system_volumes_prefix(parts: List[str]) -> bool:
    """True for `/System` alone or `/System/Volumes/...` (any case): a glob there could reach a volume."""
    keys = component_keys(parts[:2])
    return keys == ["system"] or keys == ["system", "volumes"]


def is_on_removable_volume(path: Union[str, Path]) -> bool:
    """True when the path is, or after following its symlinks resolves into, a removable volume.

    Never stats, reads, or lists anything once the resolved prefix is on a volume.
    """
    return resolved_real_path(path) is None


def resolved_real_path(path: Union[str, Path]) -> Optional[str]:
    """The path with every symlink and `..` resolved (firmlink stripped from the answer), or None when
    it is, or may be, on a removable volume (see module docstring). Never touches a volume.

    - Components resolve literally, as the kernel does: `/System/Volumes/Data/..` is `/System/Volumes`,
      so the firmlink is never stripped from unresolved text (that would let `..` hide a volume).
    """
    text = os.fspath(path)
    if not text.startswith("/"):
        text = os.path.join(os.getcwd(), text)
    pending = [part for part in text.split("/") if part]
    resolved = []  # type: List[str]
    hops = 0
    while pending:
        part = pending.pop(0)
        if part == ".":
            continue
        if part == "..":
            if resolved:
                resolved.pop()
            continue
        resolved = resolved + [part]
        if is_volume_prefix(resolved):
            return None
        candidate = "/" + "/".join(resolved)
        try:
            mode = os.lstat(candidate).st_mode
        except OSError as stat_error:
            if stat_error.errno in (errno.ENOENT, errno.ENOTDIR):
                continue
            return None
        if not stat.S_ISLNK(mode):
            continue
        hops += 1
        if hops > MAX_SYMLINK_HOPS:
            return None
        try:
            target = os.readlink(candidate)
        except OSError:
            return None
        resolved.pop()
        if target.startswith("/"):
            resolved = []
        pending = [piece for piece in target.split("/") if piece] + pending
    if is_volume_prefix(resolved):
        return None
    answer = "/" + "/".join(strip_data_firmlink_parts(resolved))
    # Judge the returned form too: no caller may ever receive a path that is itself on a volume.
    if is_volume_prefix([part for part in answer.split("/") if part]):
        return None
    return answer


def guard_path(path: Union[str, Path]) -> None:
    """Raise RemovableVolumePathError when a path is, or resolves into, a removable volume."""
    if is_on_removable_volume(path):
        raise RemovableVolumePathError("skipped: %s is on a removable volume" % os.fspath(path))


def safe_is_file(path: Union[str, Path]) -> bool:
    """Path.is_file() that answers False, without touching it, for anything on a removable volume."""
    return not is_on_removable_volume(path) and Path(path).is_file()


def safe_is_dir(path: Union[str, Path]) -> bool:
    """Path.is_dir() that answers False, without touching it, for anything on a removable volume."""
    return not is_on_removable_volume(path) and Path(path).is_dir()


def is_volume_path_text(text: str) -> bool:
    """Text-only check (no filesystem access) used for paths read from the process table."""
    return is_volume_prefix([part for part in os.path.normpath(text).split("/") if part])
