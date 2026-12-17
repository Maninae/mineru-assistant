"""Content hash of a small directory tree (a skill folder), bounded and symlink-safe.

Python 3.9 compatible (see config.py).

- The top-level path may be a symlink (skills are often linked from a toolkit repo);
  it is followed once, unless it resolves onto a removable volume (then nothing is read).
  Nested symlinks are recorded by their link text and never followed or stat'ed, so a
  skill that links to a model-weights folder on an external volume is never touched.
- Files over the size cap contribute "oversize:<bytes>"; walking stops after the
  file cap (the count in the digest input makes a truncated walk still deterministic).
"""

import hashlib
import os
from pathlib import Path
from typing import List, Tuple

from security_scan.bounded_io import sha256_of_file
from security_scan.local_walk import walk_without_following
from security_scan.removable_volumes import lands_on_removable_volume
from security_scan.config import MAX_FILES_PER_HASHED_TREE

REMOVABLE_VOLUME_DIGEST = "removable-volume"
SKIPPED_TREE_NAMES = frozenset({"__pycache__", ".DS_Store", "node_modules", ".git", ".venv"})


def hash_directory_tree(root: Path) -> Tuple[str, int]:
    """sha256 over (relative path, file digest) pairs, sorted.

    Args:
        root: a directory or a single file (symlink allowed at the top level).
    Returns:
        (hex digest, number of entries hashed).
    """
    if lands_on_removable_volume(root):
        return REMOVABLE_VOLUME_DIGEST, 0
    resolved = Path(os.path.realpath(str(root)))
    if resolved.is_file():
        return sha256_of_file(resolved), 1
    entries = []  # type: List[str]
    for directory, subdirectory_names, file_names, link_names in walk_without_following(resolved):
        subdirectory_names[:] = [name for name in subdirectory_names if name not in SKIPPED_TREE_NAMES]
        for name in link_names:
            entries.append("%s -> %s" % ((directory / name).relative_to(resolved), os.readlink(str(directory / name))))
        for name in file_names:
            if name in SKIPPED_TREE_NAMES:
                continue
            path = directory / name
            try:
                entries.append("%s %s" % (path.relative_to(resolved), sha256_of_file(path)))
            except OSError as read_error:
                entries.append("%s unreadable:%s" % (path.relative_to(resolved), type(read_error).__name__))
        if len(entries) >= MAX_FILES_PER_HASHED_TREE:
            break
    digest = hashlib.sha256("\n".join(sorted(entries)).encode("utf-8")).hexdigest()
    return digest, len(entries)
