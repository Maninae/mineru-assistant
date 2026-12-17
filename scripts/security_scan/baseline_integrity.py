"""Is the approved baseline the one `init`/`approve` last wrote? (checks are pure; log I/O is small)

Python 3.9 compatible (see config.py).

Two independent records protect the baseline from being silently re-blessed:
  - an integrity header inside baseline.json: schema, created date, approved-item count per section;
  - `security/approvals.log`, append-only JSON lines written ONLY by `init` and `approve`, each
    carrying the sha256 of the baseline bytes it is about to write and a running hash chain
    over all previous lines (an edited or deleted line breaks the chain).
Residual risk: a process with the owner's rights that rewrites the baseline AND appends a
correctly chained log line is not detected; the chain proves the log was not edited in place.
A scan reports a CRITICAL `baseline_integrity` finding when the baseline is missing or
unusable, a section is missing or its count differs from the header, the file's sha256
differs from the last log entry, or the log itself is missing. These findings cannot be
approved: the fix is to restore the file or run `init --force-reinit --note`.
"""

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from security_scan.config import SCHEMA_VERSION
from security_scan.model import FindingKind, SeverityHint, make_finding

INTEGRITY_CATEGORY = "baseline_integrity"


def file_sha256(path: Path) -> str:
    """Hex sha256 of a file's bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def section_counts(baseline: Dict[str, Any]) -> Dict[str, int]:
    """Approved-item count per collector section."""
    return {name: len(section) for name, section in sorted(baseline.get("collectors", {}).items())}


def stamp_integrity_header(baseline: Dict[str, Any], created: str) -> None:
    """(Re)write the header to match the baseline's current sections (init and approve only)."""
    baseline["integrity"] = {"schema": SCHEMA_VERSION, "created": created, "section_counts": section_counts(baseline)}


def structure_problem(baseline: Any) -> Optional[str]:
    """Why a parsed baseline is unusable, or None when its structure is sound."""
    if not isinstance(baseline, dict):
        return "top level is not an object"
    if not isinstance(baseline.get("collectors"), dict) or not baseline["collectors"]:
        return "no approved collector sections"
    header = baseline.get("integrity")
    if not isinstance(header, dict) or not isinstance(header.get("section_counts"), dict):
        return "integrity header missing"
    if header.get("schema") != SCHEMA_VERSION:
        return "schema %r is not %r" % (header.get("schema"), SCHEMA_VERSION)
    return None


def read_approvals_log(path: Path) -> List[Dict[str, Any]]:
    """Parsed log entries in order (unparsable lines are skipped)."""
    entries = []  # type: List[Dict[str, Any]]
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def chain_hash(previous_chain: str, entry: Dict[str, Any]) -> str:
    """Running hash: sha256 of the previous entry's chain value plus this entry's content."""
    content = json.dumps({key: value for key, value in entry.items() if key != "chain_sha256"}, sort_keys=True)
    return hashlib.sha256((previous_chain + "\n" + content).encode("utf-8")).hexdigest()


def chain_is_intact(path: Path) -> bool:
    """True when every log line parses and its chain value follows from the line before."""
    previous_chain = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            return False
        if not isinstance(entry, dict) or entry.get("chain_sha256") != chain_hash(previous_chain, entry):
            return False
        previous_chain = entry["chain_sha256"]
    return True


def append_approvals_log(path: Path, event: str, date: str, ids: List[str], note: str,
                         baseline_bytes: bytes, baseline: Dict[str, Any]) -> None:
    """Append one JSON line (init/approve only) BEFORE the baseline is written.

    Records the sha256 of the exact bytes about to be written, so an interrupted run leaves a
    log entry the next scan flags and a re-run of the same command completes.
    """
    entry = {"date": date, "event": event, "ids": ids, "note": note,
             "baseline_sha256": hashlib.sha256(baseline_bytes).hexdigest(), "section_counts": section_counts(baseline)}
    previous = read_approvals_log(path) if path.exists() else []
    entry["chain_sha256"] = chain_hash(previous[-1].get("chain_sha256", "") if previous else "", entry)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


def integrity_finding(subject: str, summary: str, evidence: Dict[str, Any]) -> Dict[str, Any]:
    """One CRITICAL baseline-integrity finding."""
    return make_finding(FindingKind.RULE_VIOLATION, INTEGRITY_CATEGORY, subject, SeverityHint.CRITICAL, summary,
                        dict(evidence, rule=subject.split("|", 1)[0]))


def unusable_baseline_finding(missing: bool, earlier_snapshots: int, problem: str = "") -> Dict[str, Any]:
    """The single critical finding of a scan that has no usable baseline."""
    if missing:
        history = ("%d earlier snapshots exist, so the baseline was deleted, not never created" % earlier_snapshots
                   if earlier_snapshots else "no earlier snapshots exist; run `init` once to create it")
        return integrity_finding("baseline_missing", "The approved baseline is missing: " + history,
                                 {"earlier_snapshots": earlier_snapshots})
    return integrity_finding("baseline_invalid", "The approved baseline is unusable (%s); nothing was compared" % problem,
                             {"problem": problem, "earlier_snapshots": earlier_snapshots})


def integrity_findings(baseline: Dict[str, Any], baseline_path: Path, log_path: Path) -> List[Dict[str, Any]]:
    """Header/section mismatches and a baseline file that is not the one the log last recorded."""
    findings = []  # type: List[Dict[str, Any]]
    expected = baseline.get("integrity", {}).get("section_counts", {})
    actual = section_counts(baseline)
    for name, count in sorted(expected.items()):
        if name not in actual:
            findings.append(integrity_finding("section_missing|%s" % name,
                                              "Approved section %s was removed from the baseline without approve" % name,
                                              {"section": name, "expected_items": count}))
        elif actual[name] != count:
            findings.append(integrity_finding("section_count|%s" % name,
                                              "Approved section %s has %d items, the header says %d" % (name, actual[name], count),
                                              {"section": name, "expected_items": count, "actual_items": actual[name]}))
    for name in sorted(set(actual) - set(expected)):
        findings.append(integrity_finding("section_unexpected|%s" % name,
                                          "Baseline section %s is not in the integrity header" % name, {"section": name}))
    if not log_path.exists():
        findings.append(integrity_finding("approvals_log_missing", "security/approvals.log is missing", {}))
        return findings
    if not chain_is_intact(log_path):
        findings.append(integrity_finding("approvals_log_chain_broken",
                                          "security/approvals.log was edited or had lines removed (its hash chain is broken)", {}))
    entries = read_approvals_log(log_path)
    recorded = entries[-1].get("baseline_sha256") if entries else None
    if recorded != file_sha256(baseline_path):
        findings.append(integrity_finding("baseline_modified_outside_approve",
                                          "baseline.json differs from the version init/approve last wrote",
                                          {"log_entries": len(entries)}))
    return findings
