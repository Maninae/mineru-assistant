"""`verify-agent-writes --backup <dir>`: after the review agent runs, enforce the trust rules mechanically.

Python 3.9 compatible (see config.py).

The trigger copies baseline.json, indicators.json, SECURITY-FAQ.md, and approvals.log to a
run-scoped backup (and makes baseline.json and approvals.log read-only) before the agent
step. Afterwards this module compares and, for each file that broke a rule, restores the
backup copy:
  - baseline.json, approvals.log: must be byte-identical
  - indicators.json: every entry present before must still be present, byte-for-byte equal
    as JSON; additions must be valid (id, name, added date, https source, known check
    types with their required fields); ids unique
  - SECURITY-FAQ.md: no pre-existing line removed (append-only by line set), and the owner-confirmed
    "Resolved on this Mac" section byte-identical, in place, with no look-alike heading (faq_sections)
Each violation is a CRITICAL finding in `guard-report.json` / `.md` inside the backup dir.
Returns non-zero when anything was restored, so the trigger alerts.
"""

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from security_scan.faq_sections import resolved_section_problem
from security_scan.indicator_checks import REQUIRED_CHECK_FIELDS, glob_problem
from security_scan.model import FindingKind, SeverityHint, make_finding
from security_scan.report_markdown import BEGIN_UNTRUSTED_MARKER, END_UNTRUSTED_MARKER, finding_lines
from security_scan.workspace_files import WorkspacePaths, write_json_atomically, write_text_atomically

GUARD_CATEGORY = "agent_write_guard"
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
GUARD_REPORT_NAME = "guard-report"
GUARDED_FILE_NAMES = ("baseline.json", "approvals.log", "indicators.json", "SECURITY-FAQ.md")
ABSENT = "absent"
UNRESTORED_MARKER_PREFIX = "UNRESTORED__"


def guard_finding(rule: str, file_name: str, summary: str, evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One critical guard finding."""
    finding = make_finding(FindingKind.RULE_VIOLATION, GUARD_CATEGORY, "%s|%s" % (rule, file_name),
                           SeverityHint.CRITICAL, summary, dict(evidence or {}, rule=rule, file=file_name))
    finding.update({"status": "new", "first_seen": ""})
    return finding


def read_bytes(path: Path) -> Optional[bytes]:
    """File bytes, or None when absent."""
    return path.read_bytes() if path.exists() else None


def indicator_entries(raw: Optional[bytes]) -> Tuple[Optional[List[Any]], str]:
    """(entries, error) from indicators.json bytes."""
    if raw is None:
        return None, "missing"
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as parse_error:
        return None, "not JSON: %s" % type(parse_error).__name__
    entries = document.get("indicators") if isinstance(document, dict) else document
    return (entries, "") if isinstance(entries, list) else (None, "no indicator list")


def addition_problem(entry: Any) -> str:
    """Why a newly added indicator is invalid ("" when it is fine)."""
    if not isinstance(entry, dict):
        return "entry is not an object"
    for field in ("id", "name", "added", "source_url", "checks"):
        if not entry.get(field):
            return "missing %s" % field
    if not ISO_DATE.match(str(entry["added"])) or not str(entry["source_url"]).startswith("https://"):
        return "bad added date or source_url"
    if not isinstance(entry["checks"], list):
        return "checks is not a list"
    for check in entry["checks"]:
        fields = REQUIRED_CHECK_FIELDS.get(str(check.get("type"))) if isinstance(check, dict) else None
        if fields is None:
            return "unknown check type"
        if not all(any(check.get(option) for option in field.split("|")) for field in fields):
            return "check %s lacks a required field" % check.get("type")
        unexpected = set(check) - set(fields) - {"type", "non_loopback_only"}
        if unexpected:
            return "check %s has unsupported fields %s" % (check.get("type"), ", ".join(sorted(unexpected)))
        for key in ("pattern", "path"):
            if isinstance(check.get(key), str) and any(mark in check[key] for mark in "*?["):
                problem = glob_problem(check[key])
                if problem:
                    return "glob refused: %s" % problem
    return ""


def indicator_findings(before: Optional[bytes], after: Optional[bytes]) -> List[Dict[str, Any]]:
    """Removed/changed existing entries and invalid additions."""
    old_entries, old_error = indicator_entries(before)
    if old_entries is None:
        return []
    new_entries, new_error = indicator_entries(after)
    if new_entries is None:
        return [guard_finding("indicator_removed_or_changed", "indicators.json",
                              "The agent left indicators.json unusable (%s)" % new_error)]
    new_by_id = {}  # type: Dict[str, Any]
    for entry in new_entries:
        if isinstance(entry, dict):
            new_by_id.setdefault(str(entry.get("id")), entry)
    findings = []
    for entry in old_entries:
        identifier = str(entry.get("id")) if isinstance(entry, dict) else ""
        if new_by_id.get(identifier) != entry:
            findings.append(guard_finding("indicator_removed_or_changed", "indicators.json",
                                          "The agent removed or changed watch-list entry %s" % identifier, {"indicator_id": identifier}))
    old_ids = {str(entry.get("id")) for entry in old_entries if isinstance(entry, dict)}
    additions = [entry for entry in new_entries if not (isinstance(entry, dict) and str(entry.get("id")) in old_ids)]
    if len(new_by_id) != len(new_entries):
        findings.append(guard_finding("indicator_addition_invalid", "indicators.json", "Duplicate watch-list ids"))
    for entry in additions:
        problem = addition_problem(entry)
        if problem:
            findings.append(guard_finding("indicator_addition_invalid", "indicators.json",
                                          "A new watch-list entry is invalid: %s" % problem))
    return findings


def faq_findings(before: Optional[bytes], after: Optional[bytes]) -> List[Dict[str, Any]]:
    """A pre-existing line removed (append-only by line set), or the owner-confirmed section touched."""
    if before is None:
        return []
    old_text = before.decode("utf-8", errors="replace")
    new_text = after.decode("utf-8", errors="replace") if after is not None else ""
    findings = []
    removed = set(old_text.splitlines()) - set(new_text.splitlines())
    if removed:
        findings.append(guard_finding("faq_line_removed", "SECURITY-FAQ.md",
                                      "The agent removed %d existing FAQ lines" % len(removed), {"removed_lines": len(removed)}))
    resolved_problem = resolved_section_problem(old_text, new_text)
    if resolved_problem:
        findings.append(guard_finding("faq_resolved_section_changed", "SECURITY-FAQ.md",
                                      "The agent touched the owner-confirmed FAQ section: %s" % resolved_problem))
    return findings


def restore(backup_file: Path, live_file: Path) -> None:
    """Put the backup copy back via a temp file + rename (works even when the live file is read-only)."""
    temporary = live_file.with_name(live_file.name + ".guard-restore")
    shutil.copy2(str(backup_file), str(temporary))
    os.replace(str(temporary), str(live_file))


def sha256_or_absent(path: Path) -> str:
    """Hex sha256 of a file, or ABSENT."""
    data = read_bytes(path)
    return hashlib.sha256(data).hexdigest() if data is not None else ABSENT


def write_unrestored_marker(guard_root: Path, name: str, today: str, expected: str) -> None:
    """Leave `UNRESTORED__<file>__<date>.json`; every later scan reports it critical until the owner removes it."""
    write_json_atomically(guard_root / ("%s%s__%s.json" % (UNRESTORED_MARKER_PREFIX, name, today)),
                          {"file": name, "date": today, "expected_sha256": expected,
                           "action": "restore this file from a trusted copy, then delete this marker"})


def verify_agent_writes(paths: WorkspacePaths, backup: Path, expected: Dict[str, str], today: str) -> List[Dict[str, Any]]:
    """Check every guarded file against the hashes the trigger held in memory, restore what broke a rule.

    Args:
        paths: workspace paths.
        backup: this run's backup folder.
        expected: file name -> sha256 (or "absent") taken by the trigger BEFORE the agent ran.
        today: date stamped on any unrestorable-file marker.
    Returns:
        The critical findings (also written to guard-report.json/.md in the backup folder).

    - A backup that is missing or does not match its in-memory hash is itself a violation and is
      never used for comparison or restore.
    - A file that must be restored but has no trustworthy backup gets an UNRESTORED marker.
    """
    live = {"baseline.json": paths.baseline_file, "approvals.log": paths.approvals_log,
            "indicators.json": paths.indicators_file, "SECURITY-FAQ.md": paths.faq_file}
    findings = []  # type: List[Dict[str, Any]]
    trusted_backup = {}  # type: Dict[str, bool]
    for name in GUARDED_FILE_NAMES:
        expected_hash = expected.get(name)
        trusted_backup[name] = expected_hash is not None and sha256_or_absent(backup / name) == expected_hash
        if expected_hash is None:
            findings.append(guard_finding("guard_expected_hash_missing", name, "The trigger passed no hash for %s" % name))
        elif not trusted_backup[name]:
            findings.append(guard_finding("guard_backup_missing_or_altered", name,
                                          "The guard backup of %s is missing or altered" % name))
    for name, rule in (("baseline.json", "baseline_changed_by_agent"), ("approvals.log", "approvals_log_changed_by_agent")):
        if expected.get(name) is not None and sha256_or_absent(live[name]) != expected[name]:
            findings.append(guard_finding(rule, name, "%s changed during the scheduled agent run" % name))
    for name, check in (("indicators.json", indicator_findings), ("SECURITY-FAQ.md", faq_findings)):
        if trusted_backup[name]:
            findings += check(read_bytes(backup / name), read_bytes(live[name]))
        elif expected.get(name) is not None and sha256_or_absent(live[name]) != expected[name]:
            findings.append(guard_finding("unverifiable_change", name,
                                          "%s changed and its backup cannot be trusted, so the change cannot be checked" % name))
    guard_root = paths.mineru_home / "cache" / "security-scan" / "guard"
    restored, unrestored = [], []  # type: List[str], List[str]
    for name in sorted({finding["evidence"]["file"] for finding in findings}):
        if expected.get(name) is None or sha256_or_absent(live[name]) == expected[name]:
            continue
        if trusted_backup[name] and expected[name] != ABSENT:
            restore(backup / name, live[name])
            restored.append(name)
        else:
            write_unrestored_marker(guard_root, name, today, expected[name])
            unrestored.append(name)
    report = {"backup": str(backup), "findings": findings, "restored": restored, "unrestored": unrestored}
    write_json_atomically(backup / (GUARD_REPORT_NAME + ".json"), report)
    lines = ["# Security scan agent-write guard", "", "Restored: %s" % (", ".join(restored) or "nothing"),
             "Could not restore (marker left for the next scan): %s" % (", ".join(unrestored) or "nothing"), "",
             BEGIN_UNTRUSTED_MARKER, ""] + [line for finding in findings for line in finding_lines(finding)] + ["", END_UNTRUSTED_MARKER, ""]
    write_text_atomically(backup / (GUARD_REPORT_NAME + ".md"), "\n".join(lines))
    return findings
