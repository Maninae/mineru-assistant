"""Security scan S4 (round 5): project roots on a removable volume are skipped with a note before any
filesystem call touches them (configured or env roots, any spelling)."""

import os
import pathlib
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.config import resolve_project_roots  # noqa: E402
from security_scan.project_tree import walk_project_roots  # noqa: E402

VOLUME_ROOTS = ["/Volumes/vega/projects", "/volumes/vega/x", "/System/Volumes/Data/Volumes/vega/y"]


def test_volume_roots_are_never_touched_and_are_noted(tmp_path, monkeypatch):
    touched = []
    real_stat, real_lstat = os.stat, os.lstat

    def guarded(real):
        def call(path, *args, **kwargs):
            text = os.fsdecode(path)
            if "olumes/vega" in text:
                touched.append(text)
                raise AssertionError("touched %s" % text)
            return real(path, *args, **kwargs)
        return call

    monkeypatch.setattr(os, "stat", guarded(real_stat))
    monkeypatch.setattr(os, "lstat", guarded(real_lstat))
    # Python 3.9's pathlib binds os.stat/os.lstat at import time; guard its accessor too.
    accessor = getattr(pathlib, "_NormalAccessor", None)
    if accessor is not None:
        monkeypatch.setattr(accessor, "stat", staticmethod(guarded(real_stat)))
        monkeypatch.setattr(accessor, "lstat", staticmethod(guarded(real_lstat)))
    monkeypatch.setenv("MINERU_SECURITY_SCAN_ROOTS", os.pathsep.join(VOLUME_ROOTS + [str(tmp_path)]))
    roots = resolve_project_roots({}, tmp_path)
    tree = walk_project_roots(roots, 2)
    assert touched == []
    assert tree.roots == [tmp_path]
    assert len([note for note in tree.notes if "removable volume" in note]) == len(VOLUME_ROOTS)
