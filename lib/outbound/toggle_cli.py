"""The `bin/outbound` command: see and switch the surfaces.

    outbound status
    outbound on  <surface> [--source <name>]
    outbound off <surface> [--source <name>] [--force]
    outbound is-on <surface> [--source <name>]      prints nothing; for scripts

- Refuses to switch off the last surface that could still deliver, in general or for any source that
  has an override, unless --force. A surface that is on but not set up does not count as one.
- `--source` takes an exact name or a `*` pattern. An override equal to what the source would get
  anyway is removed, so a later general switch applies to it again.
- Exit codes: 0 done (or on), 1 refused or the config file is unusable, 2 wrong usage, 3 `is-on`: off.

Python 3.9, stdlib only.
"""

import argparse
import copy
import sys
from pathlib import Path
from typing import Dict, List, Optional

from lib.outbound.dispatcher import load_routing_or_everything_on
from lib.outbound.registry import load_surface, surface_names
from lib.outbound.routing import (
    Routing, RoutingConfigError, config_path, read_routing, routing_write_lock, workspace_root, write_routing,
)

NAME_COLUMN_WIDTH = 10
SURFACE_OFF_EXIT_CODE = 3


class ToggleRefused(Exception):
    """The switch would leave messages with nowhere to go; the text says for whom."""


def setup_problems(workspace: Path) -> Dict[str, str]:
    """Surfaces that could not deliver right now, with the reason. Sends nothing."""
    problems = {}
    for name in surface_names():
        try:
            load_surface(name).check_available(workspace)
        except Exception as problem:
            reason = str(problem) if type(problem).__module__ == "lib.outbound.surface" else type(problem).__name__
            problems[name] = reason
    return problems


def describe_scope(source: Optional[str]) -> str:
    return "every message" if source is None else f"messages from {source!r}"


def dead_scopes(routing: Routing, usable: List[str]) -> List[Optional[str]]:
    """Scopes (None = general, or an override's source) that no usable surface serves."""
    return [source for source in [None] + sorted(routing.sources)
            if not any(routing.is_on(name, source) for name in usable)]


def switched(routing: Routing, surface: str, turn_on: bool, source: Optional[str]) -> Routing:
    """A copy of `routing` with one switch changed."""
    changed = copy.deepcopy(routing)
    if source is None:
        changed.surfaces[surface] = turn_on
        return changed
    switches = changed.sources.setdefault(source, {})
    switches.pop(surface, None)
    if changed.is_on(surface, source) != turn_on:
        switches[surface] = turn_on
    if not switches:
        del changed.sources[source]
    return changed


def apply_switch(workspace: Path, surface: str, turn_on: bool, source: Optional[str], force: bool) -> None:
    """Change one switch in the config file. Raises ToggleRefused or RoutingConfigError."""
    problems = setup_problems(workspace)
    # With nothing set up (a locked Keychain, say), fall back to counting every surface.
    usable = [name for name in surface_names() if name not in problems] or list(surface_names())
    with routing_write_lock(workspace):
        current = read_routing(workspace)
        changed = switched(current, surface, turn_on, source)
        if not turn_on and not force:
            already_dead = dead_scopes(current, usable)
            newly_dead = [scope for scope in dead_scopes(changed, usable) if scope not in already_dead]
            if newly_dead:
                raise ToggleRefused(f"no surface that is set up would be left for {describe_scope(newly_dead[0])}")
        write_routing(workspace, changed)


def print_status(workspace: Path) -> None:
    """The general switches, what is not set up, and the overrides."""
    routing, problems = read_routing(workspace), setup_problems(workspace)
    print(config_path(workspace) if config_path(workspace).exists() else "no config file: every surface is on")
    for name in surface_names():
        note = f"  (not set up: {problems[name]})" if name in problems else ""
        print(f"  {name:<{NAME_COLUMN_WIDTH}}{'on' if routing.is_on(name) else 'off'}{note}")
    for source, switches in sorted(routing.sources.items()):
        states = ", ".join(f"{name} {'on' if state else 'off'}" for name, state in sorted(switches.items()))
        print(f"  only for {source!r}: {states}")
    for name in routing.unknown_surfaces():
        print(f"  WARNING: unknown surface {name!r} in the file")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="outbound", description="See and switch where outbound messages go.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show every surface and override")
    for command in ("on", "off"):
        toggle = commands.add_parser(command, help=f"turn a surface {command}")
        toggle.add_argument("surface", choices=surface_names())
        toggle.add_argument("--source", help="only for this sender (exact name, or a pattern with *)")
        if command == "off":
            toggle.add_argument("--force", action="store_true", help="even if nothing is left to deliver")
    is_on = commands.add_parser("is-on", help="exit 0 when a surface is on, 3 when it is off")
    is_on.add_argument("surface", choices=surface_names())
    is_on.add_argument("--source", help="for this sender")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    arguments = build_parser().parse_args(argv)
    workspace = workspace_root()
    if arguments.command == "is-on":
        is_on = load_routing_or_everything_on(workspace).is_on(arguments.surface, arguments.source)
        return 0 if is_on else SURFACE_OFF_EXIT_CODE
    try:
        if arguments.command != "status":
            apply_switch(workspace, arguments.surface, arguments.command == "on", arguments.source,
                         getattr(arguments, "force", False))
        print_status(workspace)
    except ToggleRefused as refused:
        print(f"Refused: {refused}. Use --force to do it anyway.", file=sys.stderr)
        return 1
    except RoutingConfigError as config_error:
        print(f"{config_path(workspace)} cannot be used: {config_error}. Until it is fixed every surface is ON.",
              file=sys.stderr)
        return 1
    return 0
