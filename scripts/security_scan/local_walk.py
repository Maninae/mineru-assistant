"""Directory walking and globbing that never follow a symlink (and so never reach /Volumes).

Python 3.9 compatible (see config.py).

`os.walk(followlinks=False)` still stats every symlink's TARGET to classify it as a
directory, which reaches into whatever volume the link points at. These helpers use
`DirEntry.is_dir(follow_symlinks=False)`: a symlink is reported by name only and its
target is never touched. `safe_glob` expands one path component at a time the same way
and refuses any directory that resolves onto a removable volume.
"""

import fnmatch
import os
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Tuple

from security_scan.removable_volumes import lands_on_removable_volume

GLOB_CHARACTERS = ("*", "?", "[")


def list_directory(directory: Path) -> Tuple[List[str], List[str], List[str]]:
    """(real subdirectories, regular files, symlinks) of one directory, sorted; nothing followed."""
    subdirectories, files, links = [], [], []  # type: List[str], List[str], List[str]
    with os.scandir(str(directory)) as entries:
        for entry in entries:
            if entry.is_symlink():
                links.append(entry.name)
            elif entry.is_dir(follow_symlinks=False):
                subdirectories.append(entry.name)
            elif entry.is_file(follow_symlinks=False):
                files.append(entry.name)
    return sorted(subdirectories), sorted(files), sorted(links)


def walk_without_following(
    root: Path, on_error: Optional[Callable[[OSError], None]] = None,
) -> Iterator[Tuple[Path, List[str], List[str], List[str]]]:
    """Top-down walk yielding (directory, subdirectories, files, symlinks); prune by editing subdirectories.

    The root itself is refused when it resolves onto a removable volume.
    """
    if lands_on_removable_volume(root):
        return
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            subdirectories, files, links = list_directory(directory)
        except OSError as list_error:
            if on_error is not None:
                on_error(list_error)
            continue
        yield directory, subdirectories, files, links
        stack.extend(directory / name for name in reversed(subdirectories))


def safe_glob(pattern: str) -> List[str]:
    """Absolute glob expanded component by component; symlinked directories are entered only
    when they do not resolve onto a removable volume."""
    parts = [part for part in os.path.abspath(pattern).split("/") if part]
    candidates = ["/"]
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        expanded = []  # type: List[str]
        for base in candidates:
            if lands_on_removable_volume(base):
                continue
            if not any(character in part for character in GLOB_CHARACTERS):
                child = os.path.join(base, part)
                if os.path.lexists(child):
                    expanded.append(child)
                continue
            try:
                subdirectories, files, links = list_directory(Path(base))
            except OSError:
                continue
            names = subdirectories + links + (files if last else [])
            expanded.extend(os.path.join(base, name) for name in names if fnmatch.fnmatchcase(name, part))
        candidates = sorted(set(expanded))
    return [path for path in candidates if not lands_on_removable_volume(path)]
