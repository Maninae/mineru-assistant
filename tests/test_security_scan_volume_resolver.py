"""Security scan R3: one resolver decides "on a removable volume" without ever touching the volume.

Real symlinks in a temp folder; a spy records every lstat/readlink. Covers the firmlink alias
(/System/Volumes/Data/Volumes/<disk> is /Volumes/<disk>), `..` after a symlink (resolved after
the link, not collapsed textually), loops and hop limits (treated as removable), and glob
validation for watch-list entries.
"""

import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan import removable_volumes  # noqa: E402
from security_scan.agent_write_guard import addition_problem  # noqa: E402
from security_scan.indicator_checks import IndicatorCheckError, evaluate_check, glob_problem  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.removable_volumes import is_on_removable_volume  # noqa: E402

VOLUME = "/Volumes/__security_scan_resolver_test__"
FIRMLINK_VOLUME = "/System/Volumes/Data" + VOLUME


@pytest.fixture
def spy(monkeypatch):
    """Record every path given to lstat/readlink; fail loudly on any volume path."""
    seen = []
    real_lstat, real_readlink = os.lstat, os.readlink

    def guard(path):
        text = os.fsdecode(path)
        seen.append(text)
        assert not text.startswith(("/Volumes/", "/System/Volumes/Data/Volumes/")), "touched %s" % text

    monkeypatch.setattr(os, "lstat", lambda path, *a, **k: (guard(path), real_lstat(path, *a, **k))[1])
    monkeypatch.setattr(os, "readlink", lambda path, *a, **k: (guard(path), real_readlink(path, *a, **k))[1])
    return seen


def test_plain_and_firmlink_volume_paths(spy):
    assert is_on_removable_volume(VOLUME + "/x")
    assert is_on_removable_volume(FIRMLINK_VOLUME + "/x")
    assert not is_on_removable_volume("/usr/bin/true")


def test_symlink_into_a_volume_through_the_firmlink(tmp_path, spy):
    (tmp_path / "link").symlink_to(FIRMLINK_VOLUME + "/models")
    assert is_on_removable_volume(tmp_path / "link" / "file")


def test_dotdot_after_a_symlink_is_resolved_after_the_link(tmp_path, spy):
    (tmp_path / "deep" / "a" / "b").mkdir(parents=True)
    (tmp_path / "jump").symlink_to(VOLUME + "/a/b")
    # Textually ~/jump/../../x collapses to tmp/x (local); really it is /Volumes/<disk>/x.
    assert is_on_removable_volume(str(tmp_path / "jump") + "/../../x")
    assert not is_on_removable_volume(str(tmp_path / "deep" / "a") + "/../a/b")


def test_relative_symlink_chains_and_loops(tmp_path, spy):
    (tmp_path / "one").symlink_to("two")
    (tmp_path / "two").symlink_to("one")
    assert is_on_removable_volume(tmp_path / "one" / "x")
    (tmp_path / "rel").symlink_to("../../../../../../../../../../.." + VOLUME)
    assert is_on_removable_volume(tmp_path / "rel" / "x")


def test_ordinary_local_paths_are_not_removable(tmp_path, spy):
    (tmp_path / "real").mkdir()
    (tmp_path / "local-link").symlink_to(tmp_path / "real")
    assert not is_on_removable_volume(tmp_path / "local-link" / "file")


@pytest.mark.parametrize("pattern", [
    "/*/x", "/**", "/Users/**/x", "/Volumes/*/x", "/System/Volumes/Data/Volumes/*/.hidden-loader", "/System/*/x",
    "/System/Volumes/*", "/*",
])
def test_dangerous_globs_are_rejected(pattern):
    assert glob_problem(pattern)
    context = MachineContext(home=Path("/nonexistent"), mineru_home=Path("/nonexistent"), project_roots=[], today="d")
    with pytest.raises(IndicatorCheckError):
        evaluate_check({"type": "path_glob", "pattern": pattern}, context)


@pytest.mark.parametrize("pattern", ["~/.cursor/extensions/anthropic.claude-code-2.1.312*", "$TMPDIR/.stk_*",
                                     "/opt/homebrew/lib/python3*/site-packages/x.pth"])
def test_seed_style_globs_are_accepted(pattern):
    assert glob_problem(pattern) == ""


def test_no_other_resolver_remains():
    assert not hasattr(removable_volumes, "lands_on_removable_volume")


def test_guard_rejects_an_agent_addition_with_a_dangerous_glob():
    entry = {"id": "x", "name": "X", "added": "2026-01-02", "source_url": "https://example.invalid",
             "checks": [{"type": "path_glob", "pattern": "/System/Volumes/Data/Volumes/*/.hidden-loader"}]}
    assert "glob" in addition_problem(entry)


def test_internal_system_volumes_are_not_removable(spy):
    # /System/Cryptexes/App resolves into /System/Volumes/Preboot: an internal system volume, not removable.
    assert not is_on_removable_volume("/System/Volumes/Preboot/Cryptexes/App/usr/libexec/x")
    assert not is_on_removable_volume("/System/Cryptexes/App/usr/libexec/SafariLaunchAgent")
