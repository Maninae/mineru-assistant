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
from security_scan.model import CollectorResult, make_item

CHROMIUM_FAMILY_DATA_DIRS = (
    "Google/Chrome", "Google/Chrome Beta", "Chromium", "BraveSoftware/Brave-Browser",
    "Microsoft Edge", "Arc/User Data", "Vivaldi",
)
EXTENSION_MESSAGE_PREFIX = "__MSG_"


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
    for applications_dir in (Path("/Applications"), context.home / "Applications"):
        if not applications_dir.is_dir():
            continue
        bundles = sorted(applications_dir.glob("*.app")) + sorted(applications_dir.glob("*/*.app"))
        for bundle in bundles:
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
            if not directory.is_dir():
                continue
            for package in sorted(directory.iterdir()):
                if package.is_dir():
                    versions = sorted(child.name for child in package.iterdir() if not child.name.startswith("."))
                    result.items.append(make_item("brew-%s|%s" % (kind, package.name), "homebrew",
                                                  facts={}, info={"versions": versions[-3:]}))
        taps_root = prefix / "Library" / "Taps"
        for tap in sorted(taps_root.glob("*/*")) if taps_root.is_dir() else []:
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
        if not modules.is_dir():
            continue
        packages = [path for path in modules.iterdir() if not path.name.startswith("@")]
        packages += [path for scope in modules.glob("@*") for path in scope.iterdir()]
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
        if not data_dir.is_dir():
            continue
        for extensions_dir in sorted(data_dir.glob("*/Extensions")):
            profile = extensions_dir.parent.name
            for extension in sorted(path for path in extensions_dir.iterdir() if path.is_dir()):
                versions = sorted(path for path in extension.iterdir() if path.is_dir())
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
