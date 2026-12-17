"""Security scan S2 (round 6): `..` next to the Data firmlink cannot hide a removable volume.

`/System/Volumes/Data/../Data/Volumes/x` is `/Volumes/x` to the kernel. The resolver applies `..`
literally and strips the firmlink only when judging each resolved prefix, so every spelling below
is off-limits with zero filesystem calls on the volume path (lstat/readlink faked).
"""

import errno
import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.removable_volumes import component_key, is_on_removable_volume  # noqa: E402

FIRMLINK = ["system", "volumes", "data"]
DIRECTORIES = {"/System", "/System/Volumes", "/System/Volumes/Data", "/fake"}
LINKS = {"/fake/firm-dotdot": "/System/Volumes/Data/../Data/Volumes/vega",
         "/fake/firm-dotdot-case": "/system/VOLUMES/data/../data/volumes/vega"}


def volume_after_firmlink(text):
    parts = [component_key(part) for part in text.split("/") if part]
    if parts[:3] == FIRMLINK:
        parts = parts[3:]
    return bool(parts) and parts[0] in ("volumes", "home", "network", "net")


@pytest.fixture
def fake_fs(monkeypatch):
    calls = []

    def lookup(path):
        text = os.fsdecode(path)
        calls.append(text)
        assert not volume_after_firmlink(text), "touched %s" % text
        folded = "/" + "/".join(component_key(part) for part in text.split("/") if part)
        return text, folded

    def fake_lstat(path, *args, **kwargs):
        text, folded = lookup(path)
        if text in LINKS:
            return os.stat_result((0o120777, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        if folded in {directory.casefold() for directory in DIRECTORIES}:
            return os.stat_result((0o040755, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        raise FileNotFoundError(errno.ENOENT, "No such file", text)

    def fake_readlink(path, *args, **kwargs):
        text, _folded = lookup(path)
        return LINKS[text]

    monkeypatch.setattr(os, "lstat", fake_lstat)
    monkeypatch.setattr(os, "readlink", fake_readlink)
    return calls


@pytest.mark.parametrize("path", [
    "/System/Volumes/Data/../Data/Volumes/x",
    "/system/volumes/data/../DATA/volumes/x",
    "/SYSTEM/Volumes/Data/./../Data/VOLUMES/vega/x",
    "/System/Volumes/Data/../Data/home/x",
    "/fake/firm-dotdot/y",
    "/fake/firm-dotdot-case/y",
])
def test_firmlink_with_dotdot_is_off_limits(path, fake_fs):
    assert is_on_removable_volume(path)


def test_ordinary_firmlink_paths_stay_allowed(fake_fs):
    assert not is_on_removable_volume("/System/Volumes/Data/Users/someone/x")
    assert not is_on_removable_volume("/System/Volumes/Data/../Preboot/Cryptexes/x")
