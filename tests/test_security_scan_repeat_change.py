"""Security scan B1 (round 5): a second change to an already-pending finding is news again, and standing
critical findings are counted in the trigger's line every day.

Driven through the real compute_findings -> annotate_first_seen -> attention_message sequence.
"""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.attention_summary import attention_message  # noqa: E402
from security_scan.diffing import annotate_first_seen, compute_findings  # noqa: E402

BASELINE = {"collectors": {"shell_startup": {"rc|~/.zshrc": {"id": "rc|~/.zshrc", "facts": {"sha256": "a" * 64}}}}}


def snapshot(sha, mtime, extra=None):
    section = {"items": [{"id": "rc|~/.zshrc", "facts": {"sha256": sha}, "info": {"mtime": mtime}, "alert": "high"}],
               "complete": True}
    section.update(extra or {})
    return {"collectors": {"shell_startup": section}}


def run_day(history, today, day_snapshot):
    findings = compute_findings(BASELINE, day_snapshot)
    history = annotate_first_seen(findings, history, today)
    report = {"date": today, "baseline_state": "compared", "findings": findings, "collector_errors": []}
    return history, findings, attention_message(report, today, weekly=False)


def test_a_second_change_to_a_pending_finding_alerts_again():
    history, findings, monday = run_day({}, "2026-01-05", snapshot("b" * 64, 1))
    changed_id = findings[0]["id"]
    assert findings[0]["status"] == "new" and changed_id in monday
    # Same changed state, only a display-only value moved: standing, quiet.
    history, findings, tuesday = run_day(history, "2026-01-06", snapshot("b" * 64, 2))
    assert findings[0]["status"] == "pending" and tuesday is None
    # Changed again: news again, same id.
    history, findings, wednesday = run_day(history, "2026-01-07", snapshot("c" * 64, 3))
    assert findings[0]["status"] == "new" and findings[0]["id"] == changed_id and changed_id in wednesday


def test_standing_critical_findings_are_counted_every_day():
    violation = {"violations": [{"rule": "approvals_log_chain_broken", "subject": "security/approvals.log",
                                 "severity_hint": "critical", "summary": "chain broken", "evidence": {}}]}
    history, findings, first = run_day({}, "2026-01-05", snapshot("a" * 64, 1, violation))
    critical_id = [finding["id"] for finding in findings if finding["severity_hint"] == "critical"][0]
    history, findings, second = run_day(history, "2026-01-06", snapshot("a" * 64, 2, violation))
    assert [finding["status"] for finding in findings if finding["id"] == critical_id] == ["pending"]
    assert second is not None and "Standing critical: 1 (%s)" % critical_id in second
