"""Tests for profile-owned entries in `recurring/` (the profile recurring overlay).

Covers:
  - A profile `recurring/example-job.md` plans as a symlink beside the
    rendered engine templates, and lands in `<target>/recurring/` on apply.
  - Engine-rendered recurring files are untouched when the profile has none.
  - A profile entry named like an engine-planned dest raises (no shadowing),
    as does a profile `.template` file.
  - A profile subdir links as one entry; `.DS_Store` never links.
  - A second apply converges (all unchanged).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Tuple

import pytest

from mineru_cli.install import (
    HydrationAction,
    HydrationActionKind,
    HydrationError,
    HydrationPlan,
    apply_plan,
    build_plan,
)


def make_recurring_layout(tmp_path: Path) -> Tuple[Path, Path, Path]:
    """Build an engine with one recurring template, an empty profile, a target path.

    Returns `(engine_root, profile_root, target_root)`.
    """
    engine = tmp_path / "clone" / "engine"
    (engine / "recurring").mkdir(parents=True)
    (engine / "recurring" / "morning-brief.md.template").write_text(
        "brief for {{USER_NAME}}", encoding="utf-8"
    )
    (engine / "recurring" / "notes.txt").write_text("engine plain file", encoding="utf-8")
    profile = tmp_path / "workspace" / "profiles" / "sam"
    profile.mkdir(parents=True)
    target = tmp_path / "workspace"
    return engine, profile, target


def plan_actions(engine: Path, profile: Path, target: Path) -> List[HydrationAction]:
    """Build a plan with a minimal context and return its actions."""
    return plan_build(engine, profile, target).actions


def plan_build(engine: Path, profile: Path, target: Path) -> HydrationPlan:
    """Build the full plan object (for apply)."""
    return build_plan(
        engine_root=engine,
        target_root=target,
        context={"USER_NAME": "Sam"},
        profile_root=profile,
    )


def actions_at(actions: List[HydrationAction], dest: Path) -> List[HydrationAction]:
    """Every action whose dest is exactly `dest`."""
    return [a for a in actions if a.dest == dest]


def write_profile_recurring_file(profile: Path, name: str, text: str = "job steps") -> Path:
    """Create `<profile>/recurring/<name>` and return its path."""
    (profile / "recurring").mkdir(exist_ok=True)
    path = profile / "recurring" / name
    path.write_text(text, encoding="utf-8")
    return path


def test_profile_recurring_file_is_planned_beside_engine_renders(tmp_path: Path) -> None:
    """The profile file links in; the engine template still renders; one MKDIR."""
    engine, profile, target = make_recurring_layout(tmp_path)
    profile_job = write_profile_recurring_file(profile, "example-job.md")

    actions = plan_actions(engine, profile, target)

    (link,) = actions_at(actions, target / "recurring" / "example-job.md")
    assert link.kind == HydrationActionKind.SYMLINK
    assert link.source == profile_job
    (render,) = actions_at(actions, target / "recurring" / "morning-brief.md")
    assert render.kind == HydrationActionKind.RENDER
    assert [a.kind for a in actions_at(actions, target / "recurring")] == [
        HydrationActionKind.MKDIR
    ]


def test_without_profile_recurring_dir_engine_files_are_unaffected(tmp_path: Path) -> None:
    """No `<profile>/recurring/` means exactly the engine walk's actions there."""
    engine, profile, target = make_recurring_layout(tmp_path)

    actions = plan_actions(engine, profile, target)

    recurring_dests = sorted(
        a.dest.name for a in actions if a.dest.parent == target / "recurring"
    )
    assert recurring_dests == ["morning-brief.md", "notes.txt"]


def test_profile_entry_colliding_with_rendered_template_raises(tmp_path: Path) -> None:
    """A profile `morning-brief.md` would shadow the engine render: refused."""
    engine, profile, target = make_recurring_layout(tmp_path)
    write_profile_recurring_file(profile, "morning-brief.md")

    with pytest.raises(HydrationError) as exc:
        plan_actions(engine, profile, target)
    message = str(exc.value)
    assert "collision" in message
    assert str(target / "recurring" / "morning-brief.md") in message
    assert "overrides/recurring/" in message


def test_profile_entry_colliding_with_engine_plain_file_raises(tmp_path: Path) -> None:
    """Plain engine files in `recurring/` are guarded the same way."""
    engine, profile, target = make_recurring_layout(tmp_path)
    write_profile_recurring_file(profile, "notes.txt")

    with pytest.raises(HydrationError, match="collision"):
        plan_actions(engine, profile, target)


def test_profile_template_file_in_recurring_raises(tmp_path: Path) -> None:
    """A profile `.template` would link unrendered; refused with a pointer."""
    engine, profile, target = make_recurring_layout(tmp_path)
    write_profile_recurring_file(profile, "example-job.md.template")

    with pytest.raises(HydrationError) as exc:
        plan_actions(engine, profile, target)
    assert "not rendered" in str(exc.value)


def test_profile_subdir_links_whole_and_finder_litter_is_skipped(tmp_path: Path) -> None:
    """A subdir is one link (like `scripts/firewall`); `.DS_Store` never links."""
    engine, profile, target = make_recurring_layout(tmp_path)
    (profile / "recurring" / "example-suite").mkdir(parents=True)
    (profile / "recurring" / "example-suite" / "step.md").write_text("x", encoding="utf-8")
    (profile / "recurring" / ".DS_Store").write_text("", encoding="utf-8")

    actions = plan_actions(engine, profile, target)

    (link,) = actions_at(actions, target / "recurring" / "example-suite")
    assert link.source == profile / "recurring" / "example-suite"
    assert not actions_at(actions, target / "recurring" / "example-suite" / "step.md")
    assert not actions_at(actions, target / "recurring" / ".DS_Store")


def test_profile_recurring_dir_gets_mkdir_when_engine_ships_none(tmp_path: Path) -> None:
    """An engine without `recurring/` still yields a real dir for the profile files."""
    _engine, profile, target = make_recurring_layout(tmp_path)
    engine = tmp_path / "bare-clone" / "engine"
    (engine / "prompts").mkdir(parents=True)
    write_profile_recurring_file(profile, "example-job.md")

    actions = plan_actions(engine, profile, target)

    assert [a.kind for a in actions_at(actions, target / "recurring")] == [
        HydrationActionKind.MKDIR
    ]
    assert actions_at(actions, target / "recurring" / "example-job.md")


def test_apply_lands_profile_file_and_second_run_converges(tmp_path: Path) -> None:
    """Apply writes the link; a second apply changes nothing."""
    engine, profile, target = make_recurring_layout(tmp_path)
    profile_job = write_profile_recurring_file(profile, "example-job.md", "steps v1")

    apply_plan(plan_build(engine, profile, target), dry_run=False)
    landed = target / "recurring" / "example-job.md"
    assert landed.is_symlink()
    assert os.readlink(landed) == str(profile_job)
    assert landed.read_text(encoding="utf-8") == "steps v1"
    assert (target / "recurring" / "morning-brief.md").read_text(encoding="utf-8") == "brief for Sam"

    second_report = apply_plan(plan_build(engine, profile, target), dry_run=False)
    assert second_report.created == 0
    assert second_report.updated == 0


def test_apply_refuses_loose_real_file_at_profile_link_path(tmp_path: Path) -> None:
    """A leftover real file where the profile link goes is refused, not clobbered."""
    engine, profile, target = make_recurring_layout(tmp_path)
    write_profile_recurring_file(profile, "example-job.md")
    (target / "recurring").mkdir(parents=True)
    (target / "recurring" / "example-job.md").write_text("loose copy", encoding="utf-8")

    with pytest.raises(HydrationError, match="real file where a symlink is planned"):
        apply_plan(plan_build(engine, profile, target), dry_run=False)
    assert (target / "recurring" / "example-job.md").read_text(encoding="utf-8") == "loose copy"
