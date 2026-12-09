"""Post-walk pass: profile-owned entries inside a recursive-template dir.

`recurring/` is rendered in place from `engine/recurring/` by the engine
walk, so it is a real dir in the target. This pass adds one symlink per
top-level entry of `<profile_root>/recurring/` beside the rendered files,
the same per-entry shape `plan_overlay_dir` gives `bin/` and `scripts/`.
That is how a profile keeps an instruction file for a job the engine does
not ship (`recurring/example-job.md`) and has it survive every install.

  - A profile entry whose dest the engine walk already planned (a render,
    an engine plain file, an engine subdir) raises: a private file never
    shadows an engine file silently. Variants go under `overrides/`.
  - A profile `*.template` raises: this pass links, it does not render.
  - `OVERLAY_IGNORED_NAMES` are skipped; a subdir links as one entry.
"""

from __future__ import annotations

from pathlib import Path
from typing import List, Set

from mineru_cli.install.plan_constants import (
    OVERLAY_IGNORED_NAMES,
    PROFILE_TEMPLATE_OVERRIDES_DIR_NAME,
    TEMPLATE_SUFFIX,
)
from mineru_cli.install.plan_guards import assert_dest_inside_target, link_location
from mineru_cli.install.plan_post_walk import make_symlink_action
from mineru_cli.install.plan_types import (
    HydrationAction,
    HydrationActionKind,
    HydrationError,
)


def plan_profile_entries_in_template_dir(
    *,
    dir_name: str,
    profile_dir: Path,
    target_root: Path,
    target_root_resolved: Path,
    already_dests: Set[Path],
) -> List[HydrationAction]:
    """Link each entry of `profile_dir` into `<target>/<dir_name>/`.

    Args:
        dir_name: the recursive-template dir (`recurring`).
        profile_dir: `<profile_root>/<dir_name>`; absent means no actions.
        target_root: the install target.
        target_root_resolved: the resolved sandbox root.
        already_dests: every dest planned so far (engine walk included);
            used for collision detection, not mutated.
    Returns:
        One SYMLINK per profile entry, preceded by a MKDIR for the dir
        when the engine walk did not already plan one.
    Raises:
        HydrationError: a collision with an engine-planned dest, or a
            profile `.template` file.
    """
    if not profile_dir.is_dir():
        return []
    dest_dir = target_root / dir_name
    actions: List[HydrationAction] = []
    if dest_dir not in already_dests:
        assert_dest_inside_target(
            dest_dir, target_root_resolved, source=None, follow_leaf=False
        )
        actions.append(
            HydrationAction(
                kind=HydrationActionKind.MKDIR,
                source=None,
                dest=dest_dir,
                note=f"profile-owned entries dir ({dir_name}/)",
            )
        )
    dir_location = link_location(dest_dir)
    for entry in sorted(profile_dir.iterdir(), key=lambda p: p.name):
        if entry.name in OVERLAY_IGNORED_NAMES:
            continue
        dest = dest_dir / entry.name
        if entry.name.endswith(TEMPLATE_SUFFIX):
            raise HydrationError(
                f"profile template {entry} is not rendered by the "
                f"{dir_name}/ overlay. Ship the plain file (drop the "
                f"`{TEMPLATE_SUFFIX}` suffix), or, for a variant of an engine "
                f"template, put it under `{PROFILE_TEMPLATE_OVERRIDES_DIR_NAME}/"
                f"{dir_name}/`."
            )
        if dest in already_dests:
            raise HydrationError(
                f"overlay collision at {dest}: {entry} (profile) and the "
                f"engine's {dir_name}/ both provide it. A private file may "
                "not shadow an engine file; rename the private one, or put "
                f"a variant under `{PROFILE_TEMPLATE_OVERRIDES_DIR_NAME}/"
                f"{dir_name}/`."
            )
        actions.append(
            make_symlink_action(
                source=entry,
                dest=dest,
                note="overlay entry (profile) -> profile copy",
                target_root_resolved=target_root_resolved,
                logical_parent=dir_location,
            )
        )
    return actions
