"""Install- and system-log evidence (the weakest grade): records an installer leaves behind.

Python 3.9 compatible (see config.py). Plain rules, read-only, nothing executed.

- Homebrew: `INSTALL_RECEIPT.json` in each formula keg (`Cellar/<name>/<version>/`) and cask
  (`Caskroom/<name>/.metadata/`): its `time` says when brew installed it. A path inside a keg
  maps to that keg's receipt.
- The installer's rendered launchd copy: a LaunchAgents plist byte-identical to
  `<workspace>/launchd/<same name>` was copied from the install's render.
- A skill-sync manifest (`manifest.json` with `lastUpdated` and a `skills` list, written by
  Claude Code's account skill sync into the synced folder itself): the skills it lists and when.
Every one of these records is written into files any program running as this user can edit,
and the sync manifest sits inside the very folder it describes. Only a Homebrew receipt may ever
help a finding reach `explained` (with a corroborated owner message naming the package); the
launchd copy and the sync manifest are context only (`can_explain` False).
"""

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from security_scan.config import HOMEBREW_PREFIXES
from security_scan.evidence_git_history import Deadline, changed_files
from security_scan.evidence_git_objects import GitReadError, local_kind, read_regular_file
from security_scan.intent_evidence_text import quoted_free_text

SAFE_PACKAGE_NAME = re.compile(r"[A-Za-z0-9@._+-]{1,100}")
MAX_RECEIPT_BYTES = 1024 * 1024
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
MAX_PLIST_BYTES = 1024 * 1024
MANIFEST_NAME = "manifest.json"
MAX_MANIFEST_SKILLS = 500


@dataclass
class InstallRecordCoverage:
    """What install records say about one finding (coverage uses evidence_git_history's constants)."""

    coverage: str
    note_phrase: str
    can_explain: bool = False
    lines: List[str] = field(default_factory=list)
    gaps: List[str] = field(default_factory=list)
    change_time: Optional[float] = None


def local_time_text(epoch: float) -> str:
    """`YYYY-MM-DD HH:MM` in the machine's local time zone."""
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))


def read_json_file(path: Path, max_bytes: int) -> Optional[dict]:
    """A small JSON object from a regular, non-symlink file, else None."""
    try:
        loaded = json.loads(read_regular_file(path, max_bytes).decode("utf-8", "replace"))
    except (GitReadError, OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def receipt_time(receipt: Optional[dict]) -> Optional[int]:
    """The receipt's integer `time` (epoch seconds), when it has one."""
    value = receipt.get("time") if receipt else None
    return value if isinstance(value, int) and value > 0 else None


def homebrew_receipts(kind: str, name: str) -> List[Tuple[str, Optional[int], dict]]:
    """(version or '', install time, receipt) for every keg or cask install of a package across prefixes."""
    if not SAFE_PACKAGE_NAME.fullmatch(name) or name in (".", ".."):
        return []
    found = []  # type: List[Tuple[str, Optional[int], dict]]
    for prefix in (Path(text) for text in HOMEBREW_PREFIXES):
        if kind == "formula":
            package_dir = prefix / "Cellar" / name
            if local_kind(package_dir) == "dir":
                for version_dir in sorted(package_dir.iterdir()):
                    if local_kind(version_dir) != "dir":
                        continue
                    receipt = read_json_file(version_dir / "INSTALL_RECEIPT.json", MAX_RECEIPT_BYTES)
                    if receipt is not None:
                        found.append((version_dir.name, receipt_time(receipt), receipt))
        else:
            receipt = read_json_file(prefix / "Caskroom" / name / ".metadata" / "INSTALL_RECEIPT.json", MAX_RECEIPT_BYTES)
            if receipt is not None:
                found.append(("", receipt_time(receipt), receipt))
    return found


def homebrew_coverage(kind: str, name: str, window_start: float, window_end: float,
                      finding_kind: Optional[str] = "added") -> InstallRecordCoverage:
    """An ADDED formula or cask is covered when a receipt for it is dated inside the window."""
    result = InstallRecordCoverage(coverage="none", note_phrase="Homebrew receipt", can_explain=True)
    if finding_kind != "added":
        result.gaps.append("only a newly added Homebrew package can be covered by its receipt")
        return result
    receipts = homebrew_receipts(kind, name)
    in_window = [(version, when, receipt) for version, when, receipt in receipts
                 if when is not None and window_start <= when <= window_end]
    for version, when, receipt in in_window[:3]:
        how = "as a dependency" if not receipt.get("installed_on_request") else "on request"
        result.lines.append("Homebrew receipt: %s %s installed %s at %s" % (
            name, quoted_free_text(version, 40) if version else "(cask)", how, local_time_text(when)))
    if in_window:
        result.coverage = "full"
        result.change_time = max(when for _version, when, _receipt in in_window)
    elif receipts:
        result.lines.append("Homebrew receipts exist for %s but none is dated inside the window" % name)
        result.gaps.append("no Homebrew receipt dated inside the window")
    else:
        result.gaps.append("no Homebrew receipt found")
    return result


def keg_of(path: Path) -> Optional[Tuple[str, str]]:
    """(formula, version) when a path lies inside a Homebrew keg (`<prefix>/Cellar/<formula>/<version>/...`)."""
    for prefix in HOMEBREW_PREFIXES:
        cellar = prefix.rstrip("/") + "/Cellar/"
        text = str(path)
        if text.startswith(cellar):
            parts = text[len(cellar):].split("/")
            if len(parts) >= 2 and SAFE_PACKAGE_NAME.fullmatch(parts[0]):
                return parts[0], parts[1]
    return None


def keg_path_coverage(path: Path, window_start: float, window_end: float,
                      finding_kind: Optional[str]) -> Optional[InstallRecordCoverage]:
    """Receipt coverage for a NEW file inside a keg (None when the path is not in a keg).

    Homebrew never rewrites an installed file in place (an upgrade is a new version folder), so a
    changed file inside an existing keg gets no coverage whatever its receipt says.
    """
    keg = keg_of(path)
    if keg is None:
        return None
    formula, version = keg
    result = InstallRecordCoverage(coverage="none", note_phrase="inside a Homebrew keg with its receipt", can_explain=True)
    if finding_kind != "added":
        result.gaps.append("a file changed inside an existing Homebrew keg version; Homebrew does not rewrite installed files")
        return result
    for receipt_version, when, _receipt in homebrew_receipts("formula", formula):
        if receipt_version != version or when is None:
            continue
        result.change_time = when
        if window_start <= when <= window_end:
            result.coverage = "full"
            result.lines.append("inside Homebrew keg %s %s, installed at %s" % (
                formula, quoted_free_text(version, 40), local_time_text(when)))
        else:
            result.lines.append("inside Homebrew keg %s %s, installed at %s (outside the window)" % (
                formula, quoted_free_text(version, 40), local_time_text(when)))
            result.gaps.append("the keg's receipt is dated outside the window")
    if not result.lines:
        result.gaps.append("no receipt for the keg holding this file")
    return result


def rendered_launchd_coverage(plist_path: Path, mineru_home: Path, window_start: float) -> Optional[InstallRecordCoverage]:
    """A LaunchAgents plist identical to the install's rendered copy (None when there is no such copy)."""
    rendered = mineru_home / "launchd" / plist_path.name
    if plist_path.parent.name != "LaunchAgents" or local_kind(rendered) != "file":
        return None
    try:
        identical = (hashlib.sha256(read_regular_file(plist_path, MAX_PLIST_BYTES)).digest()
                     == hashlib.sha256(read_regular_file(rendered, MAX_PLIST_BYTES)).digest())
        rendered_at = os.lstat(str(rendered)).st_mtime
    except (GitReadError, OSError):
        return None
    result = InstallRecordCoverage(coverage="none", note_phrase="identical to the install render")
    if not identical:
        result.gaps.append("differs from the install's rendered copy")
        return result
    result.lines.append("byte-identical to the install's rendered copy launchd/%s (written %s)" % (
        plist_path.name, local_time_text(rendered_at)))
    result.coverage = "full" if rendered_at >= window_start else "partial"
    if result.coverage == "partial":
        result.gaps.append("the rendered copy predates the window")
    return result


def find_sync_manifest(folder: Path) -> Optional[Path]:
    """`manifest.json` at the folder's top or one level down, when it has the skill-sync shape."""
    if local_kind(folder) != "dir":
        return None
    candidates = [folder / MANIFEST_NAME]
    try:
        candidates += [child / MANIFEST_NAME for child in sorted(folder.iterdir()) if local_kind(child) == "dir"]
    except OSError:
        return None
    for candidate in candidates:
        manifest = read_json_file(candidate, MAX_MANIFEST_BYTES)
        if manifest is not None and isinstance(manifest.get("skills"), list) and isinstance(manifest.get("lastUpdated"), (int, float)):
            return candidate
    return None


def sync_manifest_coverage(folder: Path, window_start: float, window_end: float,
                           deadline: Deadline) -> Optional[InstallRecordCoverage]:
    """Changed files in a synced skills folder versus the skills its manifest lists (None without a manifest)."""
    manifest_path = find_sync_manifest(folder)
    if manifest_path is None:
        return None
    manifest = read_json_file(manifest_path, MAX_MANIFEST_BYTES) or {}
    listed = {}  # type: Dict[str, str]
    for skill in manifest.get("skills", [])[:MAX_MANIFEST_SKILLS]:
        if isinstance(skill, dict) and isinstance(skill.get("name"), str):
            listed[skill["name"]] = str(skill.get("updatedAt", ""))[:10]
    synced_at = float(manifest["lastUpdated"]) / 1000.0
    prefix = "" if manifest_path.parent == folder else manifest_path.parent.name + "/"
    # Changes anywhere in the target folder count, not only under the manifest's own folder.
    inside, changed_after = changed_files(folder, window_start, window_end, deadline)
    changed = sorted(inside)
    by_skill = {}  # type: Dict[str, int]
    unlisted = 0
    for relative in changed:
        if not relative.startswith(prefix):
            unlisted += 1
            continue
        below = relative[len(prefix):]
        if below == MANIFEST_NAME or ("/" not in below and below.startswith(".")):
            continue
        top = below.split("/", 1)[0] if "/" in below else None
        if top is not None and top in listed:
            by_skill[top] = by_skill.get(top, 0) + 1
        else:
            unlisted += 1
    result = InstallRecordCoverage(coverage="none", note_phrase="listed by the skill sync manifest", change_time=synced_at)
    result.lines.append("skill-sync manifest last written %s; %d file(s) changed in the window" % (
        local_time_text(synced_at), len(changed)))
    for skill_name, count in sorted(by_skill.items(), key=lambda pair: -pair[1])[:5]:
        result.lines.append("%d file(s) under %s, a skill the manifest lists (updated upstream %s)" % (
            count, quoted_free_text(skill_name, 60), quoted_free_text(listed[skill_name], 12) or "date not given"))
    if unlisted:
        result.gaps.append("%d changed file(s) are under folders the manifest does not list" % unlisted)
    if changed_after:
        result.gaps.append("%d file(s) were rewritten after the scan, so their state at scan time is unknown" % changed_after)
    if synced_at < window_start:
        result.gaps.append("the manifest was last written before the window")
    if by_skill and not unlisted and not changed_after and window_start <= synced_at:
        result.coverage = "full"
    elif by_skill:
        result.coverage = "partial"
    return result
