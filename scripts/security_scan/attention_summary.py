"""The trigger's own one-line verdict on today's scan, computed mechanically, never by the agent.

Python 3.9 compatible (see config.py). The trigger runs `attention-line` BEFORE the review agent
starts and sends the result after the agent step whatever the agent did, so a silent, failed,
hung, or misbehaving agent cannot hide a finding from the owner.

- Attention needed: any NEW critical/high finding (new = first day in its current state, so a pending
  item that changes again is new again), any watch-list match, any STANDING critical finding (broken
  approvals chain, unrestored guard marker, ...), any collector error, or no completed comparison.
- Standing items (status `pending`, not watch-list matches) stay quiet on weekdays and are counted
  in the Sunday status line.
- The line carries counts and finding ids only, never finding text: ids are re-validated against
  SAFE_FINDING_ID, so nothing an attacker can shape reaches the message.
"""

from datetime import date
from typing import Any, Dict, List, Optional

from security_scan.model import FindingKind, FindingStatus, SeverityHint
from security_scan.untrusted_text import is_safe_finding_id

URGENT_SEVERITIES = (SeverityHint.CRITICAL.value, SeverityHint.HIGH.value)
MAX_IDS_LISTED = 8
MALFORMED_ID_TEXT = "(malformed id)"
SUNDAY_WEEKDAY = 6
COMPARED_STATE = "compared"


def is_weekly_status_day(today: str) -> bool:
    """True on Sundays, when the line also reports standing items."""
    return date.fromisoformat(today).weekday() == SUNDAY_WEEKDAY


def listed_ids(findings: List[Dict[str, Any]]) -> str:
    """`N (id, id, ...)` with at most MAX_IDS_LISTED ids, each validated."""
    if not findings:
        return "0"
    shown = [finding.get("id") if is_safe_finding_id(str(finding.get("id", ""))) else MALFORMED_ID_TEXT
             for finding in findings[:MAX_IDS_LISTED]]
    more = ", +%d more" % (len(findings) - MAX_IDS_LISTED) if len(findings) > MAX_IDS_LISTED else ""
    return "%d (%s%s)" % (len(findings), ", ".join(shown), more)


def standing_counts(standing: List[Dict[str, Any]]) -> str:
    """`N (critical C, high H)`."""
    critical = sum(1 for finding in standing if finding.get("severity_hint") == SeverityHint.CRITICAL.value)
    high = sum(1 for finding in standing if finding.get("severity_hint") == SeverityHint.HIGH.value)
    return "%d (critical %d, high %d)" % (len(standing), critical, high)


def attention_message(report: Optional[Dict[str, Any]], today: str, weekly: bool) -> Optional[str]:
    """The trigger's message for today's raw report, or None when nothing needs saying.

    Args:
        report: today's raw report, or None when there is no completed one.
        today: YYYY-MM-DD.
        weekly: also report standing items (Sunday status).
    """
    brief = "Brief: briefs_security/security-scan-%s.md." % today
    if report is None:
        return ("Security scan %s: needs attention. There is no completed mechanical report today "
                "(the scan failed or hung); see logs/security-scan/. %s" % (today, brief))
    findings = list(report.get("findings", []))
    errors = list(report.get("collector_errors", []))
    watch = [finding for finding in findings if finding.get("kind") == FindingKind.INDICATOR_MATCH.value]
    new_urgent = [finding for finding in findings
                  if finding.get("kind") != FindingKind.INDICATOR_MATCH.value
                  and finding.get("status") == FindingStatus.NEW.value
                  and finding.get("severity_hint") in URGENT_SEVERITIES]
    standing = [finding for finding in findings
                if finding.get("kind") != FindingKind.INDICATOR_MATCH.value
                and finding.get("status") == FindingStatus.PENDING.value]
    standing_critical = [finding for finding in standing
                         if finding.get("severity_hint") == SeverityHint.CRITICAL.value]
    state = str(report.get("baseline_state", ""))
    uncompared = state != COMPARED_STATE
    if not (uncompared or new_urgent or watch or standing_critical or errors):
        if not weekly:
            return None
        return "Security scan %s weekly status: nothing new needs attention. Standing items: %s. %s" % (
            today, standing_counts(standing), brief)
    parts = ["Security scan %s: needs attention." % today]
    if uncompared:
        state_text = state if is_safe_finding_id_like_state(state) else "unknown"
        parts.append("No comparison against the baseline today (state: %s)." % state_text)
    parts.append("New critical/high: %s." % listed_ids(new_urgent))
    parts.append("Watch-list matches: %s." % listed_ids(watch))
    parts.append("Standing critical: %s." % listed_ids(standing_critical))
    parts.append("Collector errors: %s." % listed_ids(errors))
    parts.append("Standing items: %s." % standing_counts(standing))
    parts.append(brief)
    return " ".join(parts)


def is_safe_finding_id_like_state(state: str) -> bool:
    """baseline_state values are short snake_case words; anything else is not echoed."""
    return 0 < len(state) <= 40 and all(character.isalnum() and character.isascii() or character == "_"
                                        for character in state)
