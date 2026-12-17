"""The approved baseline: create it, seed collectors it has never seen, and approve changes.

Python 3.9 compatible (see config.py).

`approve_findings` is the ONLY function that changes approved entries; the CLI
`approve` command is its only caller. The scan itself may only (a) create the
baseline on the first run and (b) add a section for a collector the baseline has
never contained (a collector added to the engine later, or one that failed on the
first run). Neither touches an existing approved item.

Approval semantics, per finding kind:
  - added / changed: the item from today's snapshot becomes the approved item
  - removed: the approved item is dropped
  - rule_violation / indicator_match: the finding id is recorded under "accepted"
    (indicator matches only by explicit `--id`, never by `--all`)
  - collector_error: cannot be approved
Every approval appends {date, finding_id, kind, category, summary, note} to "approvals".
"""

import copy
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from security_scan.config import SCHEMA_VERSION
from security_scan.diffing import compute_findings
from security_scan.model import FindingKind

ITEM_KINDS = (FindingKind.ADDED.value, FindingKind.CHANGED.value, FindingKind.REMOVED.value)
ACCEPT_KINDS = (FindingKind.RULE_VIOLATION.value, FindingKind.INDICATOR_MATCH.value)
NOT_IN_APPROVE_ALL = (FindingKind.INDICATOR_MATCH.value, FindingKind.COLLECTOR_ERROR.value)


def collector_items_by_id(section: Dict[str, Any]) -> Dict[str, Any]:
    """item id -> item for one snapshot collector section."""
    return {item["id"]: item for item in section.get("items", [])}


def seedable(section: Dict[str, Any]) -> bool:
    """A collector section is trustworthy enough to become a baseline only when complete."""
    return bool(section.get("complete", True))


def create_baseline(snapshot: Dict[str, Any], today: str) -> Dict[str, Any]:
    """A new baseline from every complete collector in the first snapshot."""
    baseline = {"schema": SCHEMA_VERSION, "created": today, "collectors": {}, "accepted": {}, "approvals": []}
    seed_missing_collectors(baseline, snapshot)
    return baseline


def seed_missing_collectors(baseline: Dict[str, Any], snapshot: Dict[str, Any]) -> List[str]:
    """Add sections for complete collectors the baseline has never seen; return their names."""
    seeded = []  # type: List[str]
    collectors = baseline.setdefault("collectors", {})
    for name, section in sorted(snapshot.get("collectors", {}).items()):
        if name not in collectors and seedable(section):
            collectors[name] = collector_items_by_id(section)
            seeded.append(name)
    return seeded


@dataclass
class ApprovalOutcome:
    """What approve did: the updated baseline plus which requested ids were used or refused."""

    baseline: Dict[str, Any]
    approved: List[Dict[str, Any]] = field(default_factory=list)
    refused: List[str] = field(default_factory=list)
    unknown_ids: List[str] = field(default_factory=list)


def select_findings(findings: List[Dict[str, Any]], approve_all: bool, requested_ids: List[str]) -> ApprovalOutcome:
    """Pick the findings to approve; collect unknown and refused ids (no baseline change yet)."""
    outcome = ApprovalOutcome(baseline={})
    by_id = {finding["id"]: finding for finding in findings}
    if approve_all:
        outcome.approved = [finding for finding in findings if finding["kind"] not in NOT_IN_APPROVE_ALL]
        return outcome
    for requested in requested_ids:
        finding = by_id.get(requested)
        if finding is None:
            outcome.unknown_ids.append(requested)
        elif finding["kind"] == FindingKind.COLLECTOR_ERROR.value:
            outcome.refused.append(requested)
        else:
            outcome.approved.append(finding)
    return outcome


def approve_findings(
    baseline: Dict[str, Any], snapshot: Dict[str, Any], note: str, today: str,
    approve_all: bool = False, requested_ids: Optional[List[str]] = None,
) -> ApprovalOutcome:
    """Fold the selected pending findings into a COPY of the baseline.

    Args:
        baseline: current approved state (not mutated).
        snapshot: the newest snapshot (what "today" looks like).
        note: why the owner approved (required by the CLI, stored per item).
        today: YYYY-MM-DD stamped on each approval.
        approve_all: every pending finding except indicator matches and collector errors.
        requested_ids: specific finding ids (indicator matches allowed here).
    Returns:
        ApprovalOutcome with the new baseline (the caller writes it).
    """
    findings = compute_findings(baseline, snapshot)
    outcome = select_findings(findings, approve_all, list(requested_ids or []))
    updated = copy.deepcopy(baseline)
    collectors = updated.setdefault("collectors", {})
    accepted = updated.setdefault("accepted", {})
    approvals = updated.setdefault("approvals", [])
    for finding in outcome.approved:
        category, subject, kind = finding["category"], finding["subject"], finding["kind"]
        if kind in ITEM_KINDS:
            section = collectors.setdefault(category, {})
            if kind == FindingKind.REMOVED.value:
                section.pop(subject, None)
            else:
                section[subject] = collector_items_by_id(snapshot["collectors"][category])[subject]
        elif kind in ACCEPT_KINDS:
            accepted[finding["id"]] = {"date": today, "note": note, "summary": finding["summary"]}
        approvals.append({"date": today, "finding_id": finding["id"], "kind": kind, "category": category,
                          "summary": finding["summary"], "note": note})
    outcome.baseline = updated
    return outcome
