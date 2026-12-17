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

import itertools  # noqa: E402
import random  # noqa: E402

from security_scan.referenced_scripts import resolve_local_file  # noqa: E402
from security_scan.removable_volumes import component_key, is_on_removable_volume, resolved_real_path  # noqa: E402

FIRMLINK = ["system", "volumes", "data"]
DIRECTORIES = {"/System", "/System/Volumes", "/System/Volumes/Data", "/fake"}
LINKS = {"/fake/firm-dotdot": "/System/Volumes/Data/../Data/Volumes/vega",
         "/fake/firm-dotdot-case": "/system/VOLUMES/data/../data/volumes/vega",
         "/fake/firm-double": "/System/Volumes/Data/./System/volumes/DATA/../Data/Volumes/vega"}


def volume_after_firmlink(text):
    """Off-limits after stripping EVERY leading firmlink prefix (the test's independent oracle)."""
    parts = [component_key(part) for part in text.split("/") if part]
    while parts[:3] == FIRMLINK:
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
    "/System/Volumes/Data/System/Volumes/Data/Volumes/vega/evil.sh",
    "/System/Volumes/Data/System/Volumes/Data/System/Volumes/Data/Volumes/vega/evil.sh",
    "/system/VOLUMES/data/SYSTEM/volumes/Data/volumes/vega/evil.sh",
    "/System/Volumes/Data/./System/Volumes/Data/../Data/Volumes/vega/evil.sh",
    "/System/Volumes/Data/System/./Volumes/../Volumes/Data/./Volumes/vega/evil.sh",
    "/fake/firm-double/evil.sh",
])
def test_firmlink_with_dotdot_is_off_limits(path, fake_fs):
    assert is_on_removable_volume(path)


def test_ordinary_firmlink_paths_stay_allowed(fake_fs):
    assert not is_on_removable_volume("/System/Volumes/Data/Users/someone/x")
    assert not is_on_removable_volume("/System/Volumes/Data/../Preboot/Cryptexes/x")


@pytest.mark.parametrize("word", [
    "/System/Volumes/Data/System/Volumes/Data/Volumes/vega/evil.sh",
    "/System/Volumes/Data/./SYSTEM/Volumes/data/../Data/Volumes/vega/evil.sh",
    "/fake/firm-double/evil.sh",
])
def test_resolve_local_file_never_touches_a_volume(word, fake_fs):
    assert resolve_local_file(word, None) is None
    assert not [call for call in fake_fs if volume_after_firmlink(call)]


def generated_volume_paths(count, seed=7):
    """Firmlink prefixes repeated 1-3 times, random case, `.`, `..` detours, `//`, trailing slash."""
    generator = random.Random(seed)

    def cased(word):
        return "".join(character.upper() if generator.random() < 0.5 else character.lower() for character in word)

    for _ in range(count):
        parts = []
        for _repeat in range(generator.randint(1, 3)):
            for word in ("System", "Volumes", "Data"):
                parts.append(cased(word))
                roll = generator.random()
                if roll < 0.2:
                    parts.append(".")
                elif roll < 0.35:
                    parts.extend(["..", cased(word)])
        parts.extend([cased("Volumes"), "x", "f"])
        separator = "//" if generator.random() < 0.3 else "/"
        yield "/" + separator.join(parts) + ("/" if generator.random() < 0.3 else "")


def test_generated_firmlink_spellings_never_return_or_stat_a_volume_path(fake_fs):
    paths = list(itertools.islice(generated_volume_paths(400), 400))
    assert len(set(paths)) > 200
    for path in paths:
        assert resolved_real_path(path) is None, path
    assert not [call for call in fake_fs if volume_after_firmlink(call)]
