"""Where the scan reads and writes, plus the small file utilities it needs.

Python 3.9 compatible (see config.py).

Write rules (who may write which file):
  - `security/baseline.json`: created by the first `scan`; afterwards ONLY `approve`
    changes existing entries (a scan may add the section of a collector the baseline
    has never seen, which is creation, not approval).
  - `security/indicators.json`, `security/SECURITY-FAQ.md`: seeded from the engine
    templates when absent; never overwritten by the scanner.
  - `cache/security-scan/`: snapshots, raw reports, first-seen dates (scanner-owned);
    old dated files go to the Trash through the `trash` CLI, never unlinked.

`security/` may be a symlink into the private profile that does not exist yet (a
fresh install links it before the first write); ensure_directory creates the target.
"""

import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List

from health_watchdog.subprocess_deadline import run_with_deadline
from security_scan.bounded_io import SAFE_COMMAND_CWD, command_environment

from security_scan.config import (
    APPROVALS_LOG_FILE_NAME,
    BASELINE_FILE_NAME,
    FAQ_FILE_NAME,
    FAQ_TEMPLATE,
    INDICATORS_FILE_NAME,
    INDICATORS_TEMPLATE,
    JOB_NAME,
    PRIVATE_CONFIG_RELATIVE_PATH,
    RAW_NAME_PREFIX,
    SECURITY_DIR_NAME,
    SNAPSHOT_NAME_PREFIX,
)

TRASH_BIN_CANDIDATES = ("/usr/bin/trash", "/opt/homebrew/bin/trash", "/usr/local/bin/trash")
TRASH_DEADLINE_SECONDS = 30


@dataclass
class WorkspacePaths:
    """Every path the scan touches, resolved against one workspace root."""

    mineru_home: Path
    security_dir: Path
    baseline_file: Path
    indicators_file: Path
    faq_file: Path
    snapshot_dir: Path
    raw_dir: Path
    first_seen_file: Path
    private_config_file: Path
    approvals_log: Path

    @classmethod
    def for_home(cls, mineru_home: Path) -> "WorkspacePaths":
        """Standard layout under a workspace root."""
        security_dir = mineru_home / SECURITY_DIR_NAME
        cache_dir = mineru_home / "cache" / JOB_NAME
        return cls(
            mineru_home=mineru_home,
            security_dir=security_dir,
            baseline_file=security_dir / BASELINE_FILE_NAME,
            indicators_file=security_dir / INDICATORS_FILE_NAME,
            faq_file=security_dir / FAQ_FILE_NAME,
            snapshot_dir=cache_dir / "snapshots",
            raw_dir=cache_dir / "raw",
            first_seen_file=cache_dir / "first-seen.json",
            private_config_file=mineru_home / PRIVATE_CONFIG_RELATIVE_PATH,
            approvals_log=security_dir / APPROVALS_LOG_FILE_NAME,
        )

    def snapshot_path(self, date_text: str) -> Path:
        """`snapshots/security-snapshot__date=YYYY-MM-DD.json`."""
        return self.snapshot_dir / ("%s%s.json" % (SNAPSHOT_NAME_PREFIX, date_text))

    def raw_path(self, date_text: str, suffix: str) -> Path:
        """`raw/security-scan-raw__date=YYYY-MM-DD.<suffix>`."""
        return self.raw_dir / ("%s%s.%s" % (RAW_NAME_PREFIX, date_text, suffix))


def ensure_directory(path: Path) -> None:
    """mkdir -p that also creates the target of a dangling symlink at `path`."""
    if os.path.islink(str(path)) and not path.exists():
        Path(os.path.realpath(str(path))).mkdir(parents=True, exist_ok=True)
        return
    path.mkdir(parents=True, exist_ok=True)


def json_bytes(payload: Any) -> bytes:
    """The exact bytes write_json_atomically writes (callers hash these before writing)."""
    return (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")


def write_bytes_atomically(path: Path, data: bytes) -> None:
    """Write bytes via a temp file, fsync, then os.replace: readers see the old or the new file, never half."""
    ensure_directory(path.parent)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(str(temporary), str(path))


def write_json_atomically(path: Path, payload: Any) -> None:
    """Write JSON atomically (see write_bytes_atomically)."""
    write_bytes_atomically(path, json_bytes(payload))


def write_text_atomically(path: Path, text: str) -> None:
    """Text twin of write_json_atomically."""
    ensure_directory(path.parent)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.replace(str(temporary), str(path))


def read_json(path: Path) -> Any:
    """Parsed JSON; raises OSError / ValueError for the caller to handle."""
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def seed_from_templates(paths: WorkspacePaths) -> List[str]:
    """Copy the FAQ and indicator templates into `security/` when absent; return what was seeded."""
    ensure_directory(paths.security_dir)
    seeded = []  # type: List[str]
    for template, destination in ((FAQ_TEMPLATE, paths.faq_file), (INDICATORS_TEMPLATE, paths.indicators_file)):
        if destination.exists() or not template.is_file():
            continue
        shutil.copyfile(str(template), str(destination))
        seeded.append(destination.name)
    return seeded


def dropped_dated_files(directory: Path, prefix: str, keep_dates: int) -> List[Path]:
    """Files (prefix + YYYY-MM-DD + any suffix) older than the newest `keep_dates` dates.

    Dates sort lexically (ISO format); every file of a dropped date is returned.
    """
    if not directory.is_dir():
        return []
    by_date = {}  # type: Dict[str, List[Path]]
    for path in directory.iterdir():
        if path.name.startswith(prefix) and not path.name.endswith(".tmp"):
            by_date.setdefault(path.name[len(prefix):len(prefix) + 10], []).append(path)
    dropped_dates = sorted(by_date)[:-keep_dates] if len(by_date) > keep_dates else []
    return sorted(path for date_text in dropped_dates for path in by_date[date_text])


def trash_with_cli(paths: List[Path]) -> List[str]:
    """Move files to the Trash with the macOS `trash` CLI (recoverable; nothing is unlinked).

    Returns:
        Error lines for files that could not be trashed (they stay in place).
    """
    if not paths:
        return []
    trash_bin = next((candidate for candidate in TRASH_BIN_CANDIDATES if os.path.isfile(candidate)), TRASH_BIN_CANDIDATES[0])
    outcome = run_with_deadline([trash_bin] + [str(path) for path in paths], TRASH_DEADLINE_SECONDS,
                                env=command_environment(), cwd=SAFE_COMMAND_CWD)
    if outcome.succeeded:
        return []
    return ["retention: trash failed (%s rc=%s); %d old files left in place" % (
        outcome.status, outcome.returncode, len(paths))]


def prune_dated_files(
    directory: Path, prefix: str, keep_dates: int, trash: Callable[[List[Path]], List[str]] = trash_with_cli,
) -> List[str]:
    """Trash every file older than the newest `keep_dates` dates; return error lines."""
    return trash(dropped_dated_files(directory, prefix, keep_dates))
