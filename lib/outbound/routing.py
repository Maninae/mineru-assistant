"""Which surfaces are on: reads and writes `<MINERU_HOME>/config/outbound.json`.

    {"surfaces": {"telegram": true, "webchat": true},
     "sources": {"nightly-job": {"telegram": false}, "morning-*": {"webchat": false}}}

- Read on every send, so a toggle needs no restart.
- No file, or a surface the file does not mention: on.
- An override in `sources` beats `surfaces`. An exact source name beats a `*` pattern, and a longer
  pattern beats a shorter one (brief names carry a date, hence patterns).
- A file that cannot be used counts as "every surface on" plus a loud line: an extra copy is better
  than a lost alert. An unknown surface name alone only warns; the other switches still hold.

Python 3.9, stdlib only.
"""

import contextlib
import fcntl
import fnmatch
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from lib.outbound.registry import surface_names

CONFIG_RELATIVE_PATH = Path("config") / "outbound.json"
DEFAULT_CONFIG_MODE = 0o644

SurfaceSwitches = Dict[str, bool]


class RoutingConfigError(Exception):
    """The config file exists but cannot be used; the text says why."""


@dataclass
class Routing:
    """The switches as written in the file. Missing entries mean on."""

    surfaces: SurfaceSwitches = field(default_factory=dict)
    sources: Dict[str, SurfaceSwitches] = field(default_factory=dict)

    def is_on(self, surface: str, source: Optional[str] = None) -> bool:
        """Whether `surface` is on, for `source` when given, else in general."""
        override = None if source is None else self.override_for(surface, source)
        return self.surfaces.get(surface, True) if override is None else override

    def override_for(self, surface: str, source: str) -> Optional[bool]:
        """The most specific `sources` entry that mentions `surface`, or None."""
        exact = self.sources.get(source, {})
        if surface in exact:
            return exact[surface]
        patterns = [pattern for pattern, switches in self.sources.items()
                    if surface in switches and fnmatch.fnmatchcase(source, pattern)]
        if not patterns:
            return None
        return self.sources[max(patterns, key=lambda pattern: (len(pattern), pattern))][surface]

    def unknown_surfaces(self) -> List[str]:
        """Names in the file that no adapter has (a typo, or a surface this version lacks)."""
        named = set(self.surfaces).union(*self.sources.values())
        return sorted(named - set(surface_names()))


def workspace_root() -> Path:
    """The install root, from the environment at call time."""
    return Path(os.environ.get("MINERU_HOME") or str(Path.home() / ".mineru"))


def config_path(workspace: Path) -> Path:
    return Path(workspace) / CONFIG_RELATIVE_PATH


def parse_switches(raw: Any, where: str) -> SurfaceSwitches:
    """A `{surface: true|false}` object, or RoutingConfigError."""
    if not isinstance(raw, dict):
        raise RoutingConfigError(f"{where} must be an object")
    for surface, switch in raw.items():
        if not isinstance(switch, bool):
            raise RoutingConfigError(f"{where}.{surface} must be true or false")
    return dict(raw)


def read_routing(workspace: Path) -> Routing:
    """The file as written; an empty Routing when there is none. Raises RoutingConfigError."""
    path = config_path(workspace)
    if not os.path.lexists(str(path)):
        return Routing()
    try:
        # is_file() itself raises when a folder on the way to a link's target cannot be searched.
        if not path.is_file():   # a link whose target is gone is a lost config, not "no config"
            raise RoutingConfigError("not a readable file (a broken link?)")
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as read_error:
        raise RoutingConfigError(f"unreadable ({type(read_error).__name__})")
    if not isinstance(raw, dict):
        raise RoutingConfigError("the top level must be an object")
    unknown_keys = sorted(set(raw) - {"surfaces", "sources"})
    if unknown_keys:
        raise RoutingConfigError(f"unknown key {unknown_keys[0]!r}")
    raw_sources = raw.get("sources", {})
    if not isinstance(raw_sources, dict):
        raise RoutingConfigError("sources must be an object")
    return Routing(parse_switches(raw.get("surfaces", {}), "surfaces"),
                   {source: parse_switches(switches, f"sources.{source}") for source, switches in raw_sources.items()})


@contextlib.contextmanager
def routing_write_lock(workspace: Path) -> Iterator[None]:
    """Hold an exclusive lock on the config's folder, so two toggles cannot undo each other."""
    target = Path(os.path.realpath(str(config_path(workspace))))
    target.parent.mkdir(parents=True, exist_ok=True)
    folder_fd = os.open(str(target.parent), os.O_RDONLY)
    try:
        fcntl.flock(folder_fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(folder_fd)


def write_routing(workspace: Path, routing: Routing) -> None:
    """Replace the file atomically. A symlink stays a symlink: its target is what gets replaced."""
    target = Path(os.path.realpath(str(config_path(workspace))))
    mode = target.stat().st_mode & 0o777 if target.exists() else DEFAULT_CONFIG_MODE
    document = {"surfaces": dict({name: True for name in surface_names()}, **routing.surfaces),
                "sources": {source: switches for source, switches in sorted(routing.sources.items()) if switches}}
    temp_fd, temp_name = tempfile.mkstemp(prefix=".outbound-", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(temp_fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(document, indent=2, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, mode)
        os.replace(temp_name, str(target))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise
