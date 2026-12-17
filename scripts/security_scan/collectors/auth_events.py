"""Collector: last-24 h authentication and malware-detection events from the unified log.

Python 3.9 compatible (see config.py).

One bounded `/usr/bin/log show --last 24h --style ndjson` with a narrow predicate
(`log` alone is a zsh builtin, hence the full path). Output is summarized as counts
plus a few sample lines; nothing is stored as a baseline item because counts change
daily. Findings are rule violations scoped to TODAY (their id includes the date):
  - XProtect reported a threat, or Gatekeeper/syspolicy blocked something: `high`
  - failed SSH or login/screen-sharing authentication attempts: `review`
sudo invocations are counted (distinct sudo processes) and reported as a note.
"""

import json
from typing import Dict, List

from security_scan.bounded_io import describe_failure, run_command
from security_scan.config import MAX_SAMPLE_LINES, UNIFIED_LOG_DEADLINE_SECONDS
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, SeverityHint, make_violation

LOG_BIN = "/usr/bin/log"
LOG_PREDICATE = (
    '(process == "sudo") '
    'OR (process BEGINSWITH "sshd" AND (eventMessage CONTAINS[c] "fail" OR eventMessage CONTAINS[c] "invalid user")) '
    'OR (subsystem BEGINSWITH "com.apple.XProtect" AND (eventMessage CONTAINS[c] "detected" '
    'OR eventMessage CONTAINS[c] "malware" OR eventMessage CONTAINS[c] "remediat")) '
    'OR (process == "syspolicyd" AND subsystem == "com.apple.syspolicy" '
    'AND (eventMessage CONTAINS[c] "blocked" OR eventMessage CONTAINS[c] "not allowed")) '
    'OR ((process == "loginwindow" OR process == "authd" OR process == "screensharingd") '
    'AND eventMessage CONTAINS[c] "authentication fail")'
)
BENIGN_XPROTECT_MARKERS = ("NoThreatDetected", "No threat detected", "Status: NoThreat")
SAMPLE_MESSAGE_CHARS = 200


def classify_event(event: Dict[str, object]) -> str:
    """Category for one ndjson log event: sudo, ssh_failure, login_failure, malware, blocked, or ""."""
    process = str(event.get("processImagePath", "")).rsplit("/", 1)[-1]
    subsystem = str(event.get("subsystem") or "")
    message = str(event.get("eventMessage") or "")
    lowered = message.lower()
    if process == "sudo":
        return "sudo"
    if process.startswith("sshd"):
        return "ssh_failure"
    if subsystem.startswith("com.apple.XProtect") or process.startswith("XProtect"):
        return "" if any(marker in message for marker in BENIGN_XPROTECT_MARKERS) else "malware"
    if process == "syspolicyd":
        return "blocked"
    if "authentication fail" in lowered:
        return "login_failure"
    return ""


def summarize_events(ndjson_text: str) -> Dict[str, Dict[str, object]]:
    """{category: {"count": n, "samples": [...]}}; sudo counts distinct processes, not lines."""
    summary = {}  # type: Dict[str, Dict[str, object]]
    sudo_processes = set()  # type: set
    for line in ndjson_text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        category = classify_event(event)
        if not category:
            continue
        if category == "sudo":
            sudo_processes.add(event.get("processID"))
            continue
        bucket = summary.setdefault(category, {"count": 0, "samples": []})
        bucket["count"] = int(bucket["count"]) + 1
        samples = bucket["samples"]  # type: List[str]
        if len(samples) < MAX_SAMPLE_LINES:
            samples.append(str(event.get("eventMessage", ""))[:SAMPLE_MESSAGE_CHARS])
    summary["sudo"] = {"count": len(sudo_processes), "samples": []}
    return summary


def collect(context: MachineContext) -> CollectorResult:
    """Run the bounded log query and turn the counts into today-scoped violations."""
    outcome = run_command([LOG_BIN, "show", "--last", "24h", "--style", "ndjson", "--predicate", LOG_PREDICATE],
                          UNIFIED_LOG_DEADLINE_SECONDS)
    if not outcome.succeeded:
        return CollectorResult(complete=False, errors=["unified log query: %s" % describe_failure(outcome)])
    summary = summarize_events(outcome.stdout)
    result = CollectorResult(notes=["last 24 h: %s" % ", ".join(
        "%s=%s" % (category, summary[category]["count"]) for category in sorted(summary))])
    rules = (
        ("malware", "xprotect_reported_threat", "XProtect reported a threat or remediation", SeverityHint.HIGH),
        ("blocked", "gatekeeper_blocked_software", "Gatekeeper/syspolicy blocked software", SeverityHint.HIGH),
        ("ssh_failure", "failed_ssh_attempts", "Failed SSH authentication attempts", SeverityHint.REVIEW),
        ("login_failure", "failed_login_attempts", "Failed login or screen-sharing authentication", SeverityHint.REVIEW),
    )
    for category, rule, label, severity in rules:
        bucket = summary.get(category)
        if not bucket or not bucket["count"]:
            continue
        result.violations.append(make_violation(
            rule, "%s|%s" % (category, context.today), "%s in the last 24 h: %d events" % (label, bucket["count"]),
            {"count": bucket["count"], "samples": bucket["samples"]}, severity))
    return result
