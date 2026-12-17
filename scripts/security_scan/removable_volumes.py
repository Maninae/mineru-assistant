"""Keep the scan off removable volumes: decide from path strings and symlink text alone.

Python 3.9 compatible (see config.py).

A background job touching a removable or external volume has crashed the window server
on this kind of machine, and a launchd daemon opening one can hang. So nothing under
`/Volumes/` is ever stat'ed, listed, opened, hashed, or code-signed by this job.

`lands_on_removable_volume` walks a path one component at a time from `/`, lstat-ing only
components that are NOT under /Volumes and following symlinks by their link TEXT
(readlink), so it answers without ever touching the volume itself.
"""

import os
from pathlib import Path
from typing import Union

REMOVABLE_VOLUME_ROOT = "/Volumes/"
MAX_SYMLINK_HOPS = 40


class RemovableVolumePathError(OSError):
    """Raised instead of touching a path that is, or resolves into, a removable volume."""


def is_volume_path_text(text: str) -> bool:
    """True when the (normalized) path string is under /Volumes."""
    normalized = os.path.normpath(text)
    return normalized == REMOVABLE_VOLUME_ROOT.rstrip("/") or normalized.startswith(REMOVABLE_VOLUME_ROOT)


def lands_on_removable_volume(path: Union[str, Path]) -> bool:
    """True when the path, after following any symlinks in it, is under /Volumes.

    A component that does not exist ends the walk (the rest cannot redirect anywhere).
    """
    text = os.path.abspath(os.fspath(path))
    remaining = [part for part in text.split("/") if part]
    current = "/"
    hops = 0
    while remaining:
        candidate = os.path.join(current, remaining.pop(0))
        if is_volume_path_text(candidate):
            return True
        if not os.path.islink(candidate):
            current = candidate
            continue
        hops += 1
        if hops > MAX_SYMLINK_HOPS:
            return True
        target = os.readlink(candidate)
        target = target if target.startswith("/") else os.path.join(current, target)
        target = os.path.normpath(target)
        if is_volume_path_text(target):
            return True
        remaining = [part for part in target.split("/") if part] + remaining
        current = "/"
    return is_volume_path_text(current)


def guard_path(path: Union[str, Path]) -> None:
    """Raise RemovableVolumePathError when a path is, or resolves into, a removable volume."""
    if lands_on_removable_volume(path):
        raise RemovableVolumePathError("skipped: %s is on a removable volume" % os.fspath(path))


def safe_is_file(path: Union[str, Path]) -> bool:
    """Path.is_file() that answers False, without touching it, for anything on a removable volume."""
    return not lands_on_removable_volume(path) and Path(path).is_file()


def safe_is_dir(path: Union[str, Path]) -> bool:
    """Path.is_dir() that answers False, without touching it, for anything on a removable volume."""
    return not lands_on_removable_volume(path) and Path(path).is_dir()
