"""Content hash of a small directory tree (a skill folder), bounded and symlink-safe.

Python 3.9 compatible (see config.py).

- The top-level path may be a symlink (skills are often linked from a toolkit repo);
  it is followed once. Nested symlinks are recorded by their target text, not followed,
  so a skill that links to a model-weights folder on an external volume is never read.
- Files over the size cap contribute "oversize:<bytes>"; walking stops after the
  file cap (the count in the digest input makes a truncated walk still deterministic).
"""

import hashlib
import os
from pathlib import Path
from typing import List, Tuple

from security_scan.bounded_io import sha256_of_file
from security_scan.config import MAX_FILES_PER_HASHED_TREE

SKIPPED_TREE_NAMES = frozenset({"__pycache__", ".DS_Store", "node_modules", ".git", ".venv"})


def hash_directory_tree(root: Path) -> Tuple[str, int]:
    """sha256 over (relative path, file digest) pairs, sorted.

    Args:
        root: a directory or a single file (symlink allowed at the top level).
    Returns:
        (hex digest, number of entries hashed).
    """
    resolved = root.resolve()
    if resolved.is_file():
        return sha256_of_file(resolved), 1
    entries = []  # type: List[str]
    for directory_text, subdirectory_names, file_names in os.walk(str(resolved)):
        subdirectory_names[:] = sorted(name for name in subdirectory_names if name not in SKIPPED_TREE_NAMES)
        directory = Path(directory_text)
        for name in sorted(file_names):
            if name in SKIPPED_TREE_NAMES:
                continue
            path = directory / name
            relative = str(path.relative_to(resolved))
            if os.path.islink(str(path)):
                entries.append("%s -> %s" % (relative, os.readlink(str(path))))
            else:
                try:
                    entries.append("%s %s" % (relative, sha256_of_file(path)))
                except OSError as read_error:
                    entries.append("%s unreadable:%s" % (relative, type(read_error).__name__))
            if len(entries) >= MAX_FILES_PER_HASHED_TREE:
                break
        if len(entries) >= MAX_FILES_PER_HASHED_TREE:
            break
        for name in list(subdirectory_names):
            if os.path.islink(str(directory / name)):
                entries.append("%s/ -> %s" % (str((directory / name).relative_to(resolved)), os.readlink(str(directory / name))))
                subdirectory_names.remove(name)
    digest = hashlib.sha256("\n".join(sorted(entries)).encode("utf-8")).hexdigest()
    return digest, len(entries)
