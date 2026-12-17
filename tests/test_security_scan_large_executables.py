"""Security scan S3 (round 6): referenced executables and hook/launch programs are stream-hashed whatever
their size, so a same-size replacement of a large binary is a change; a hash that runs out of time is a
collector error (which raises the attention line), never a size-only fallback; FIFOs are refused."""

import os
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import bounded_io  # noqa: E402
from security_scan.config import MAX_HASHED_FILE_BYTES  # noqa: E402
from security_scan.model import CollectorResult  # noqa: E402
from security_scan.referenced_scripts import add_script_items  # noqa: E402


def big_file(path, fill):
    path.write_bytes(fill * (MAX_HASHED_FILE_BYTES + 1024))
    path.chmod(0o755)
    return path


def script_digest(path):
    result = CollectorResult()
    add_script_items([path], "hook", True, result)
    assert not result.errors, result.errors
    return result.items[0]["facts"]["sha256"]


def test_same_size_replacement_of_a_large_executable_changes_the_digest(tmp_path):
    binary = big_file(tmp_path / "hook-binary", b"a")
    before = script_digest(binary)
    big_file(binary, b"b")
    after = script_digest(binary)
    assert not before.startswith("oversize") and before != after


def test_hash_over_its_time_limit_is_an_error_not_a_size(tmp_path, monkeypatch):
    binary = big_file(tmp_path / "slow-binary", b"a")
    monkeypatch.setattr(bounded_io, "EXECUTABLE_HASH_DEADLINE_SECONDS", 0.0)
    result = CollectorResult()
    add_script_items([binary], "hook", True, result)
    assert result.items == [] and result.errors and "oversize" not in str(result.errors)


def test_fifo_is_refused_without_blocking(tmp_path):
    fifo = tmp_path / "pipe"
    os.mkfifo(str(fifo))
    try:
        bounded_io.sha256_of_executable(fifo)
    except OSError:
        return
    raise AssertionError("a FIFO was hashed")
