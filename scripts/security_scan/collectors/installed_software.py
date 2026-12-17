"""Collector: installed software drift (apps, Homebrew, global npm, Chrome-family extensions).

Python 3.9 compatible (see config.py).

Everything is read from the filesystem (no `brew`/`npm` processes): app Info.plists,
Homebrew's Cellar/Caskroom/Taps directories, global node_modules package.json
files, and each browser profile's Extensions folder. Versions are info only, so
routine updates are quiet; a NEW item is `review`. App signer teams (one bounded
codesign per app) are facts, so an app re-signed by a different team is `changed`.
"""

import json
import plistlib
from pathlib import Path
from typing import Dict, List, Optional

from security_scan.bounded_io import display_path, read_text_in_process
from security_scan.config import HOMEBREW_PREFIXES
from security_scan.machine_context import MachineContext
from security_scan.local_walk import list_directory, safe_glob
from security_scan.process_inventory import REMOVABLE_VOLUME_SIGNER
from security_scan.removable_volumes import lands_on_removable_volume, safe_is_dir
from security_scan.model import CollectorResult, make_item

CHROMIUM_FAMILY_DATA_DIRS = (
    "Google/Chrome", "Google/Chrome Beta", "Chromium", "BraveSoftware/Brave-Browser",
    "Microsoft Edge", "Arc/User Data", "Vivaldi",
)
EXTENSION_MESSAGE_PREFIX = "__MSG_"
APPLICATION_DIRECTORIES = (Path("/Applications"),)


def directory_names(directory: Path) -> List[str]:
    """Sorted names of real subdirectories and of symlinks that do not lead onto a removable volume."""
    if not safe_is_dir(directory):
        return []
    subdirectories, _files, links = list_directory(directory)
    return sorted(subdirectories + [name for name in links if safe_is_dir(directory / name)])


def read_plist(path: Path) -> Dict[str, object]:
    """Parsed plist dict, or {} when missing/invalid."""
    try:
        with open(path, "rb") as handle:
            loaded = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def collect_applications(context: MachineContext, result: CollectorResult) -> None:
    """Apps in /Applications and ~/Applications (one level, plus one nested folder level)."""
    for applications_dir in APPLICATION_DIRECTORIES + (context.home / "Applications",):
        if not safe_is_dir(applications_dir):
            continue
        bundles = [Path(path) for path in safe_glob(str(applications_dir / "*.app")) + safe_glob(str(applications_dir / "*" / "*.app"))]
        for bundle in sorted(bundles):
            if lands_on_removable_volume(bundle):
                result.items.append(make_item("app|%s|removable-volume" % display_path(bundle), "applications",
                                              facts={"signer": REMOVABLE_VOLUME_SIGNER}))
                continue
            info = read_plist(bundle / "Contents" / "Info.plist")
            bundle_id = str(info.get("CFBundleIdentifier", "") or bundle.name)
            executable_name = str(info.get("CFBundleExecutable", "") or "")
            executable = bundle / "Contents" / "MacOS" / executable_name if executable_name else bundle
            signer = context.signatures.signer_of(str(executable))
            result.items.append(make_item(
                "app|%s|%s" % (display_path(bundle), bundle_id), "applications", facts={"signer": signer},
                info={"version": str(info.get("CFBundleShortVersionString", ""))}))


def collect_homebrew(result: CollectorResult) -> None:
    """Formulae (Cellar), casks (Caskroom), and taps for each Homebrew prefix present."""
    for prefix in (Path(text) for text in HOMEBREW_PREFIXES):
        for kind, directory in (("formula", prefix / "Cellar"), ("cask", prefix / "Caskroom")):
            if not safe_is_dir(directory):
                continue
            for name in directory_names(directory):
                versions = [version for version in directory_names(directory / name) if not version.startswith(".")]
                result.items.append(make_item("brew-%s|%s" % (kind, name), "homebrew",
                                              facts={}, info={"versions": versions[-3:]}))
        taps_root = prefix / "Library" / "Taps"
        for tap in [Path(path) for path in safe_glob(str(taps_root / "*" / "*"))]:
            result.items.append(make_item("brew-tap|%s/%s" % (tap.parent.name, tap.name), "homebrew", facts={}))


def package_version(package_json: Path) -> Optional[str]:
    """`version` from a package.json, or None."""
    try:
        return str(json.loads(read_text_in_process(package_json)).get("version", ""))
    except (OSError, ValueError, AttributeError):
        return None


def collect_global_npm(result: CollectorResult) -> None:
    """Global npm packages (scoped packages included) under each Homebrew prefix's lib/node_modules."""
    for prefix in HOMEBREW_PREFIXES:
        modules = Path(prefix) / "lib" / "node_modules"
        if not safe_is_dir(modules):
            continue
        top_level = directory_names(modules)
        packages = [modules / name for name in top_level if not name.startswith("@")]
        packages += [modules / scope / name for scope in top_level if scope.startswith("@")
                     for name in directory_names(modules / scope)]
        for package in sorted(packages):
            name = package.name if package.parent == modules else "%s/%s" % (package.parent.name, package.name)
            result.items.append(make_item("npm-global|%s" % name, "npm", facts={},
                                          info={"version": package_version(package / "package.json")}))


def extension_name(manifest: Dict[str, object]) -> str:
    """Manifest name, or "(localized)" when it is a __MSG_ placeholder."""
    name = str(manifest.get("name", ""))
    return "(localized)" if name.startswith(EXTENSION_MESSAGE_PREFIX) else name[:80]


def collect_browser_extensions(context: MachineContext, result: CollectorResult) -> None:
    """One item per (browser, profile, extension id); version and name are info."""
    support = context.home / "Library" / "Application Support"
    for browser_dir in CHROMIUM_FAMILY_DATA_DIRS:
        data_dir = support / browser_dir
        if not safe_is_dir(data_dir):
            continue
        for extensions_dir in [Path(path) for path in safe_glob(str(data_dir / "*" / "Extensions"))]:
            profile = extensions_dir.parent.name
            for extension in [extensions_dir / name for name in directory_names(extensions_dir)]:
                versions = [extension / name for name in directory_names(extension)]
                manifest = {}  # type: Dict[str, object]
                if versions:
                    try:
                        manifest = json.loads(read_text_in_process(versions[-1] / "manifest.json"))
                    except (OSError, ValueError):
                        manifest = {}
                result.items.append(make_item(
                    "browser-extension|%s|%s|%s" % (browser_dir, profile, extension.name), "browsers", facts={},
                    info={"name": extension_name(manifest), "version": versions[-1].name if versions else ""}))


def collect(context: MachineContext) -> CollectorResult:
    """All software sources; a failing source is marked so its items are not reported removed."""
    result = CollectorResult()
    steps = (
        ("applications", lambda: collect_applications(context, result)),
        ("homebrew", lambda: collect_homebrew(result)),
        ("npm", lambda: collect_global_npm(result)),
        ("browsers", lambda: collect_browser_extensions(context, result)),
    )  # type: List
    for source, step in steps:
        try:
            step()
        except OSError as step_error:
            result.errors.append("%s: %s" % (source, step_error))
            result.failed_sources.append(source)
    return result
