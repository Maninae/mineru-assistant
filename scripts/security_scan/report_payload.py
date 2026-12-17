"""Build the raw report payload (the JSON source of truth the Markdown view is rendered from). Pure.

Python 3.9 compatible (see config.py).

Two shapes, same keys:
  - a compared report: findings vs the approved baseline, collector errors, per-collector inventory;
  - an unusable-baseline report: exactly one critical finding (baseline missing or invalid),
    nothing compared, no inventory.
"""

from typing import Any, Dict, List, Optional

from security_scan.config import SCHEMA_VERSION
from security_scan.model import FindingKind

# How many of the newest init/approve log entries each report shows to the reviewer.
OWNER_APPROVALS_SHOWN = 30


def inventory_rows(snapshot: Dict[str, Any], baseline: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Per collector: item count, unchanged-vs-baseline count, seconds, completeness, notes."""
    rows = {}  # type: Dict[str, Dict[str, Any]]
    for name, section in snapshot["collectors"].items():
        approved = baseline.get("collectors", {}).get(name)
        unchanged = None
        if approved is not None:
            unchanged = sum(1 for item in section["items"]
                            if item["id"] in approved and approved[item["id"]].get("facts") == item.get("facts"))
        rows[name] = {"items": len(section["items"]), "unchanged": unchanged, "seconds": section["seconds"],
                      "complete": section["complete"], "notes": section["notes"]}
    return rows


def severity_status_counts(findings: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    """{severity: {status: count}} over the given findings."""
    counts = {}  # type: Dict[str, Dict[str, int]]
    for finding in findings:
        row = counts.setdefault(finding["severity_hint"], {})
        row[finding["status"]] = row.get(finding["status"], 0) + 1
    return counts


def owner_approval_rows(log_entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The newest OWNER_APPROVALS_SHOWN init/approve entries as {date, event, ids, note}."""
    return [{"date": entry.get("date"), "event": entry.get("event"), "ids": list(entry.get("ids") or []),
             "note": entry.get("note")} for entry in log_entries[-OWNER_APPROVALS_SHOWN:]]


def build_report(date: str, findings: List[Dict[str, Any]], total_seconds: float,
                 snapshot: Optional[Dict[str, Any]] = None, baseline: Optional[Dict[str, Any]] = None,
                 baseline_state: str = "compared", log_entries: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """The payload; `snapshot`/`baseline` are None for an unusable-baseline report."""
    errors = [finding for finding in findings if finding["kind"] == FindingKind.COLLECTOR_ERROR.value]
    others = [finding for finding in findings if finding["kind"] != FindingKind.COLLECTOR_ERROR.value]
    baseline = baseline or {}
    return {
        "date": date, "schema": SCHEMA_VERSION, "baseline_state": baseline_state,
        "baseline_created_on": baseline.get("integrity", {}).get("created", baseline.get("created")),
        "approval_count": len(baseline.get("approvals", [])),
        "baseline_item_count": sum(len(section) for section in baseline.get("collectors", {}).values()),
        "summary": {"by_severity_status": severity_status_counts(others), "total_findings": len(others),
                    "collector_errors": len(errors)},
        "findings": others, "collector_errors": errors,
        "inventory": inventory_rows(snapshot, baseline) if snapshot is not None else {},
        "total_seconds": round(total_seconds, 1),
        "owner_approvals": owner_approval_rows(log_entries or []),
    }
