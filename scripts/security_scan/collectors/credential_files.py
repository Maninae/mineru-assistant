"""Collector: permission hygiene of agent and developer credential files.

Python 3.9 compatible (see config.py).

Presence, mode, size, and mtime only: contents are never read or hashed. A file
readable by group or others is a `high` rule violation (an infostealer running as
another local user, or a shared machine account, could read the token). `.env`
files come from the project walk.
"""

from pathlib import Path
from typing import List

from security_scan.bounded_io import display_path, file_mode_octal
from security_scan.config import CREDENTIAL_FILE_PATHS, GROUP_OR_WORLD_READ_BITS
from security_scan.machine_context import MachineContext
from security_scan.removable_volumes import safe_is_dir, safe_is_file
from security_scan.model import CollectorResult, make_item, make_violation


def candidate_credential_files(context: MachineContext) -> List[Path]:
    """Known credential paths that exist, plus `.env` files under the project roots."""
    paths = [path for path in CREDENTIAL_FILE_PATHS if safe_is_file(path)]
    if context.project_tree is not None:
        paths.extend(context.project_tree.env_files)
    return paths


def collect(context: MachineContext) -> CollectorResult:
    """One item per credential file (facts = mode); violations for group/world-readable ones."""
    result = CollectorResult()
    if context.project_tree is None:
        result.complete = False
        result.errors.append("project walk unavailable; .env files not checked")
    for path in candidate_credential_files(context):
        shown = display_path(path)
        try:
            mode = file_mode_octal(path)
            stats = path.stat()
        except OSError as stat_error:
            result.errors.append("cannot stat %s: %s" % (shown, stat_error))
            continue
        result.items.append(make_item("credential|%s" % shown, "files", facts={"mode": mode},
                                      info={"bytes": stats.st_size, "mtime": int(stats.st_mtime)}))
        if int(mode, 8) & GROUP_OR_WORLD_READ_BITS:
            result.violations.append(make_violation(
                "credential_file_readable_by_others", shown,
                "%s is readable by other users (mode %s); `chmod 600` it" % (shown, mode), {"mode": mode}))
    return result
