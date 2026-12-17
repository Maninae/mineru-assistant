"""Compare today's snapshot with the approved baseline and produce findings (pure).

Python 3.9 compatible (see config.py). No I/O: dicts in, finding dicts out.

Snapshot shape: {"date", "collectors": {name: {"items", "complete", "failed_sources",
"errors", "violations", "indicator_matches", ...}}}. Baseline shape: {"collectors":
{name: {item_id: item}}, "accepted": {finding_id: {...}}, "approvals": [...]}.

Rules:
  - added / changed: severity = the item's own alert hint (high or review).
  - removed: review; suppressed when the collector was incomplete today, the
    item's source failed (an unreadable source is not evidence something left), or
    the collector is observational (report_removed False: not running is not news).
  - a collector section the baseline lacks is diffed against nothing: every item is `added`
    and stays pending until approved (a scan never seeds the baseline).
  - rule violations and indicator matches are reported every day until fixed or
    explicitly accepted via `approve`; indicator matches are always `critical`.
  - collector errors are always reported and can never be accepted.
"""

import hashlib
import json
import re
from typing import Any, Dict, List

from security_scan.model import SETUP_SECTION_NAME, FindingKind, FindingStatus, SEVERITY_ORDER, SeverityHint, make_finding

DIGITS = re.compile(r"\d+")


def item_summary_label(item_id: str) -> str:
    """Readable form of an item id for summaries (the `|` separators become spaces)."""
    return item_id.replace("|", " ")


def diff_collector(name: str, approved: Dict[str, Any], section: Dict[str, Any]) -> List[Dict[str, Any]]:
    """added / changed / removed findings for one collector."""
    findings = []  # type: List[Dict[str, Any]]
    today_items = {item["id"]: item for item in section.get("items", [])}
    for item_id, item in sorted(today_items.items()):
        severity = SeverityHint(item.get("alert", SeverityHint.REVIEW.value))
        previous = approved.get(item_id)
        if previous is None:
            findings.append(make_finding(
                FindingKind.ADDED, name, item_id, severity, "New in %s: %s" % (name, item_summary_label(item_id)),
                {"facts": item.get("facts", {}), "info": item.get("info", {})}))
        elif previous.get("facts") != item.get("facts"):
            findings.append(make_finding(
                FindingKind.CHANGED, name, item_id, severity, "Changed in %s: %s" % (name, item_summary_label(item_id)),
                {"approved_facts": previous.get("facts", {}), "facts_today": item.get("facts", {}),
                 "info": item.get("info", {})}))
    if not section.get("complete", True) or not section.get("report_removed", True):
        return findings
    failed_sources = set(section.get("failed_sources", []))
    for item_id, previous in sorted(approved.items()):
        if item_id in today_items or previous.get("source") in failed_sources:
            continue
        findings.append(make_finding(
            FindingKind.REMOVED, name, item_id, SeverityHint.REVIEW,
            "Gone from %s: %s" % (name, item_summary_label(item_id)), {"approved_facts": previous.get("facts", {})}))
    return findings


def error_findings(name: str, section: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One collector_error finding per error line (digits ignored in identity, so timings do not churn ids)."""
    return [make_finding(FindingKind.COLLECTOR_ERROR, name, "%s|%s" % (name, DIGITS.sub("#", error)),
                         SeverityHint.REVIEW, "%s: %s" % (name, error), {"error": error})
            for error in section.get("errors", [])]


def violation_and_indicator_findings(name: str, section: Dict[str, Any]) -> List[Dict[str, Any]]:
    """rule_violation and indicator_match findings of one collector section."""
    findings = []  # type: List[Dict[str, Any]]
    for violation in section.get("violations", []):
        findings.append(make_finding(
            FindingKind.RULE_VIOLATION, name, "%s|%s" % (violation["rule"], violation["subject"]),
            SeverityHint(violation.get("severity_hint", SeverityHint.HIGH.value)), violation["summary"],
            dict(violation.get("evidence", {}), rule=violation["rule"])))
    for match in section.get("indicator_matches", []):
        findings.append(make_finding(
            FindingKind.INDICATOR_MATCH, name, match["indicator_id"], SeverityHint.CRITICAL,
            "Known-bad trace matched: %s" % match["name"],
            {"indicator_id": match["indicator_id"], "source_url": match.get("source_url", ""),
             "evidence": match.get("evidence", [])}))
    return findings


def compute_findings(baseline: Dict[str, Any], snapshot: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every finding for today, accepted ones removed, sorted by severity then category.

    Args:
        baseline: the approved state.
        snapshot: today's snapshot.
    """
    accepted = baseline.get("accepted", {})
    approved_collectors = baseline.get("collectors", {})
    findings = []  # type: List[Dict[str, Any]]
    for name, section in sorted(snapshot.get("collectors", {}).items()):
        findings.extend(error_findings(name, section))
        findings.extend(finding for finding in violation_and_indicator_findings(name, section)
                        if finding["id"] not in accepted)
        if name != SETUP_SECTION_NAME:
            findings.extend(diff_collector(name, approved_collectors.get(name, {}), section))
    findings.sort(key=lambda finding: (SEVERITY_ORDER[SeverityHint(finding["severity_hint"])],
                                       finding["category"], finding["kind"], finding["subject"]))
    return findings


# Evidence keys that are display-only (versions, mtimes): a change there is not news.
DISPLAY_ONLY_EVIDENCE_KEYS = ("info",)


def finding_state_digest(finding: Dict[str, Any]) -> str:
    """Short digest of what the finding says about the machine today (its compared evidence).

    The finding id is (kind, category, subject) only, so a pending item that changes AGAIN keeps
    its id; this digest is what makes that second change new. Digits in collector-error text are
    masked, as in the error's id, so timings do not churn.
    """
    evidence = {key: value for key, value in finding.get("evidence", {}).items()
                if key not in DISPLAY_ONLY_EVIDENCE_KEYS}
    if finding.get("kind") == FindingKind.COLLECTOR_ERROR.value:
        evidence = {"error": DIGITS.sub("#", str(evidence.get("error", "")))}
    canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def first_seen_key(finding: Dict[str, Any]) -> str:
    """History key: the finding id plus the digest of its current state."""
    return "%s|%s" % (finding["id"], finding_state_digest(finding))


def annotate_first_seen(findings: List[Dict[str, Any]], first_seen: Dict[str, str], today: str) -> Dict[str, str]:
    """Fill each finding's first_seen/status from history; return the history for today's findings only.

    - History is keyed by `first_seen_key` (id + state digest): a finding is `new` on the first day
      it is seen in its current state, so a pending item that changes again is `new` again.
    """
    updated = {}  # type: Dict[str, str]
    for finding in findings:
        key = first_seen_key(finding)
        seen = first_seen.get(key, today)
        if seen > today:
            seen = today
        finding["first_seen"] = seen
        finding["status"] = (FindingStatus.NEW if seen == today else FindingStatus.PENDING).value
        updated[key] = seen
    return updated
