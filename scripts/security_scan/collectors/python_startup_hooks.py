"""Collector: Python `.pth` files that contain executable lines (startup hooks).

Python 3.9 compatible (see config.py).

Any line in a `.pth` file that starts with `import` is executed on EVERY interpreter
start, even if the package is never imported; hijacked PyPI releases use this for
persistence that survives uninstall. Identity = (file name, sha256), so the same
virtualenv/setuptools hook copied into fifty venvs is one item (locations are info).

Searched: Homebrew site-packages (incl. Cellar libexec envs), the user site, uv tool
and uv-managed Python installs, and every virtualenv found by the project walk.
"""

from pathlib import Path
from typing import Dict, List

from security_scan.bounded_io import display_path, read_text_in_process, sha256_of_file
from security_scan.config import HOMEBREW_PREFIXES
from security_scan.local_walk import list_directory, safe_glob
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, make_item

EXECUTABLE_LINE_PREFIXES = ("import ", "import\t")
MAX_LOCATIONS_LISTED = 5
SITE_PACKAGES_SUFFIXES = ("lib/python*/site-packages", "*/lib/python*/site-packages")


def site_packages_directories(context: MachineContext) -> List[Path]:
    """Every site-packages directory the scan knows how to find (deduplicated, sorted)."""
    patterns = []  # type: List[str]
    for prefix in HOMEBREW_PREFIXES:
        patterns.append(prefix + "/lib/python*/site-packages")
        patterns.append(prefix + "/Cellar/*/*/libexec/lib/python*/site-packages")
        patterns.append(prefix + "/Frameworks/Python.framework/Versions/*/lib/python*/site-packages")
    patterns.append(str(context.home / "Library/Python/*/lib/python/site-packages"))
    patterns.append(str(context.home / ".local/share/uv/tools/*/lib/python*/site-packages"))
    patterns.append(str(context.home / ".local/share/uv/python/*/lib/python*/site-packages"))
    patterns.append(str(context.home / ".local/pipx/venvs/*/lib/python*/site-packages"))
    for venv_root in (context.project_tree.venv_roots if context.project_tree else []):
        patterns.extend(str(venv_root / suffix) for suffix in SITE_PACKAGES_SUFFIXES)
    found = set()  # type: set
    for pattern in patterns:
        found.update(safe_glob(pattern))
    return sorted(Path(path) for path in found)


def executable_lines(text: str) -> List[str]:
    """Lines Python's site module would exec (those starting with `import`)."""
    return [line.strip() for line in text.splitlines() if line.startswith(EXECUTABLE_LINE_PREFIXES)]


def collect(context: MachineContext) -> CollectorResult:
    """One item per distinct (name, sha256) `.pth` file with executable lines."""
    result = CollectorResult()
    if context.project_tree is None:
        result.complete = False
        result.errors.append("project walk unavailable; project virtualenvs not searched")
    items = {}  # type: Dict[str, dict]
    for site_packages in site_packages_directories(context):
        try:
            _subdirectories, file_names, _links = list_directory(site_packages)
        except OSError as list_error:
            result.errors.append("cannot list %s: %s" % (display_path(site_packages), list_error.strerror))
            continue
        for pth_path in [site_packages / name for name in file_names if name.endswith(".pth")]:
            try:
                lines = executable_lines(read_text_in_process(pth_path))
                digest = sha256_of_file(pth_path) if lines else ""
            except OSError as read_error:
                result.errors.append("cannot read %s: %s" % (display_path(pth_path), read_error))
                result.complete = False
                continue
            if not lines:
                continue
            item_id = "pth|%s|%s" % (pth_path.name, digest[:16])
            if item_id not in items:
                items[item_id] = make_item(item_id, "site-packages", facts={"name": pth_path.name, "sha256": digest},
                                           info={"first_line": lines[0][:200], "locations": []}, alert_high=True)
            locations = items[item_id]["info"]["locations"]
            locations.append(display_path(pth_path))
    for item in items.values():
        locations = item["info"]["locations"]
        item["info"] = {"first_line": item["info"]["first_line"], "location_count": len(locations),
                        "example_locations": sorted(locations)[:MAX_LOCATIONS_LISTED]}
    result.items = sorted(items.values(), key=lambda item: item["id"])
    return result
