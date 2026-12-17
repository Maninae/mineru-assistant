"""Security scan B1: the removable-volume and autofs checks are case-insensitive and Unicode-normalized
(APFS on macOS is case-insensitive: /volumes/vega is /Volumes/vega), everywhere they are used.

lstat and readlink are faked, so nothing real is touched; any call on an off-limits path fails the test.
"""

import errno
import os
import sys
import unicodedata
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.agent_write_guard import addition_problem  # noqa: E402
from security_scan.indicator_checks import glob_problem  # noqa: E402
from security_scan.removable_volumes import is_on_removable_volume, is_volume_path_text  # noqa: E402

OFF_LIMITS_ROOTS = ("volumes", "home", "network", "net")
VARIANTS = [
    "/volumes/vega/a",
    "/VOLUMES/vega/a",
    "/Volumes/vega/a",
    "/system/volumes/data/Volumes/vega/a",
    "/System/Volumes/Data/volumes/vega",
    "/SYSTEM/VOLUMES/DATA/VOLUMES/vega",
    unicodedata.normalize("NFD", "/Volumes/v\u00e9ga/a"),
    "/home/someone/x",
    "/Network/Servers/x",
    "/net/host/x",
    "/NET/host/x",
]


@pytest.fixture
def fake_fs(monkeypatch):
    """Fake lstat/readlink over a small table of symlinks; refuse any call on an off-limits path."""
    links = {"/fake/link-abs": "/volumes/vega/x", "/fake/dir/link-rel": "../../VOLUMES/vega",
             "/fake/link-firm": "/system/volumes/DATA/volumes/vega", "/fake/link-home": "/HOME/someone"}
    calls = []

    def guard(path):
        text = os.fsdecode(path)
        calls.append(text)
        first = [part for part in text.split("/") if part][:1]
        assert not (first and first[0].casefold() in OFF_LIMITS_ROOTS), "touched %s" % text

    def fake_lstat(path, *args, **kwargs):
        guard(path)
        text = os.fsdecode(path)
        if text in links:
            return os.stat_result((0o120777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        if text in ("/fake", "/fake/dir"):
            return os.stat_result((0o040755, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        raise FileNotFoundError(errno.ENOENT, "No such file", text)

    def fake_readlink(path, *args, **kwargs):
        guard(path)
        return links[os.fsdecode(path)]

    monkeypatch.setattr(os, "lstat", fake_lstat)
    monkeypatch.setattr(os, "readlink", fake_readlink)
    return calls


@pytest.mark.parametrize("path", VARIANTS)
def test_every_spelling_is_off_limits(path, fake_fs):
    assert is_on_removable_volume(path)
    assert is_volume_path_text(path)


@pytest.mark.parametrize("link", ["/fake/link-abs/y", "/fake/dir/link-rel/y", "/fake/link-firm/y", "/fake/link-home/y"])
def test_symlinks_to_any_spelling_are_off_limits(link, fake_fs):
    assert is_on_removable_volume(link)


def test_ordinary_paths_stay_allowed(fake_fs):
    assert not is_on_removable_volume("/usr/bin/true")
    assert not is_on_removable_volume("/System/Volumes/Preboot/Cryptexes/App/x")
    assert not is_on_removable_volume("/Users/someone/homework/x")


@pytest.mark.parametrize("pattern", ["/volumes/*/x/y", "/VOLUMES/vega/*", "/system/volumes/data/Volumes/*/x",
                                     "/System/Volumes/Data/volumes/vega/*", "/home/*/x/y", "/Network/x/*", "/net/h/*"])
def test_globs_refuse_every_spelling(pattern):
    assert glob_problem(pattern)
    entry = {"id": "x", "name": "X", "added": "2026-01-02", "source_url": "https://example.invalid",
             "checks": [{"type": "path_glob", "pattern": pattern}]}
    assert "glob" in addition_problem(entry)
