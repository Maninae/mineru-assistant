"""Shared data shapes: snapshot items, collector results, findings, and their enums.

Python 3.9 compatible (see config.py). Leaf module: imports only untrusted_text (itself a leaf).

An ITEM is one comparable thing a collector saw, a plain dict:
  - "id":     deterministic identity (no PIDs, no ephemeral ports, no rotating addresses)
  - "source": which sub-source produced it (a failed source suppresses "removed" findings)
  - "facts":  compared day to day; a difference is a `changed` finding
  - "info":   shown to the reader, never compared (versions, mtimes, counts)
  - "alert":  "high" when this item appearing or changing deserves a `high` hint
"""

import hashlib
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from security_scan.untrusted_text import SAFE_FINDING_ID


# Snapshot section holding errors of the shared context (ps, netstat, project walk); never baselined.
SETUP_SECTION_NAME = "scan_setup"


class FindingKind(str, Enum):
    """What kind of difference or problem a finding reports."""

    ADDED = "added"
    REMOVED = "removed"
    CHANGED = "changed"
    INDICATOR_MATCH = "indicator_match"
    RULE_VIOLATION = "rule_violation"
    COLLECTOR_ERROR = "collector_error"


class SeverityHint(str, Enum):
    """How urgently the reviewing agent should look; ordered critical > high > review."""

    CRITICAL = "critical"
    HIGH = "high"
    REVIEW = "review"


SEVERITY_ORDER = {
    SeverityHint.CRITICAL: 0,
    SeverityHint.HIGH: 1,
    SeverityHint.REVIEW: 2,
}


class FindingStatus(str, Enum):
    """`new` = first seen today; `pending` = seen before, still not approved."""

    NEW = "new"
    PENDING = "pending"


@dataclass
class CollectorResult:
    """Everything one collector returns.

    - items: comparable snapshot items (see module docstring).
    - violations: rule violations seen today (dicts from make_violation).
    - indicator_matches: known-bad traces found today (only the indicators collector sets these).
    - errors: human-readable problems; each becomes a collector_error finding.
    - failed_sources: sub-sources that could not be read, so their baseline items
      are not reported as removed.
    - complete: False when part of what the collector normally sees is missing today;
      the diff then reports nothing as `removed` for it (added/changed still count).
    - notes: one-line facts for the report (e.g. what could not be collected without a prompt).
    - report_removed: False for observational collectors (what is running or connected right
      now); a program that is simply not running today is not a finding.
    """

    items: List[Dict[str, Any]] = field(default_factory=list)
    violations: List[Dict[str, Any]] = field(default_factory=list)
    indicator_matches: List[Dict[str, Any]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    failed_sources: List[str] = field(default_factory=list)
    complete: bool = True
    notes: List[str] = field(default_factory=list)
    report_removed: bool = True
    seconds: float = 0.0


def make_item(
    item_id: str,
    source: str,
    facts: Dict[str, Any],
    info: Optional[Dict[str, Any]] = None,
    alert_high: bool = False,
) -> Dict[str, Any]:
    """Build one snapshot item.

    Args:
        item_id: deterministic identity within the collector.
        source: sub-source name (used to suppress "removed" when that source failed).
        facts: compared values (must be JSON-serializable and deterministic).
        info: displayed-only values.
        alert_high: whether a new/changed instance of this item is a `high` finding.
    Returns:
        The item dict.
    """
    return {
        "id": item_id,
        "source": source,
        "facts": facts,
        "info": info or {},
        "alert": SeverityHint.HIGH.value if alert_high else SeverityHint.REVIEW.value,
    }


def make_violation(
    rule: str,
    subject: str,
    summary: str,
    evidence: Dict[str, Any],
    severity: SeverityHint = SeverityHint.HIGH,
) -> Dict[str, Any]:
    """Build one rule violation (identity = rule + subject, so it is stable across days)."""
    return {
        "rule": rule,
        "subject": subject,
        "summary": summary,
        "evidence": evidence,
        "severity_hint": severity.value,
    }


def short_hash(*parts: str) -> str:
    """Stable 12-hex-char digest of the joined parts (finding ids, line identities)."""
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:12]


def finding_id(kind: FindingKind, category: str, subject: str) -> str:
    """Typable, stable id for a finding: `<kind-initial>-<12 hex>` (only [a-z0-9-], whatever the inputs)."""
    identifier = "%s-%s" % (kind.value[0], short_hash(kind.value, category, subject))
    if not SAFE_FINDING_ID.fullmatch(identifier):
        raise ValueError("finding id outside the safe alphabet")
    return identifier


def make_finding(
    kind: FindingKind,
    category: str,
    subject: str,
    severity: SeverityHint,
    summary: str,
    evidence: Dict[str, Any],
) -> Dict[str, Any]:
    """Build one finding; `first_seen` and `status` are filled in later from history."""
    return {
        "id": finding_id(kind, category, subject),
        "category": category,
        "kind": kind.value,
        "subject": subject,
        "severity_hint": severity.value,
        "summary": summary,
        "evidence": evidence,
        "first_seen": None,
        "status": None,
    }
