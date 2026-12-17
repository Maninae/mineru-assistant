"""Security scan: diffing, identity stability, first-seen status, baseline seeding, and approve."""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.baseline_store import approve_findings, create_baseline, seed_missing_collectors  # noqa: E402
from security_scan.collectors import network_listeners  # noqa: E402
from security_scan.diffing import annotate_first_seen, compute_findings  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.model import make_item, make_violation  # noqa: E402
from security_scan.process_inventory import ProcessRecord  # noqa: E402
from security_scan.scan_pipeline import section_of  # noqa: E402
from security_scan.socket_table import SocketRow  # noqa: E402


def section(items, **overrides):
    """A snapshot collector section with defaults."""
    base = {"items": items, "complete": True, "failed_sources": [], "errors": [], "violations": [],
            "indicator_matches": [], "notes": [], "seconds": 0.0, "report_removed": True}
    base.update(overrides)
    return base


def snapshot(date, **sections):
    """A snapshot with the given collector sections."""
    return {"date": date, "collectors": sections}


def kinds(findings):
    """(kind, subject) pairs for compact assertions."""
    return sorted((finding["kind"], finding["subject"]) for finding in findings)


HOOK = make_item("hook|~/.claude/settings.json|SessionStart|*|abc", "settings", {"command": "echo hi"}, alert_high=True)
SKILL = make_item("skill|example", "skills", {"tree_sha256": "1"})


def test_added_removed_changed_with_severity():
    baseline = create_baseline(snapshot("2026-01-01", agent=section([SKILL])), "2026-01-01")
    changed_skill = make_item("skill|example", "skills", {"tree_sha256": "2"})
    findings = compute_findings(baseline, snapshot("2026-01-02", agent=section([changed_skill, HOOK])))
    assert kinds(findings) == [("added", HOOK["id"]), ("changed", "skill|example")]
    by_kind = {finding["kind"]: finding for finding in findings}
    assert by_kind["added"]["severity_hint"] == "high"
    assert by_kind["changed"]["severity_hint"] == "review"
    assert by_kind["changed"]["evidence"]["approved_facts"] == {"tree_sha256": "1"}
    removed = compute_findings(baseline, snapshot("2026-01-02", agent=section([])))
    assert kinds(removed) == [("removed", "skill|example")]


def test_removed_suppressed_for_incomplete_failed_source_or_observational_collectors():
    baseline = create_baseline(snapshot("2026-01-01", agent=section([SKILL, HOOK])), "2026-01-01")
    assert compute_findings(baseline, snapshot("d", agent=section([], complete=False))) == []
    assert kinds(compute_findings(baseline, snapshot("d", agent=section([], failed_sources=["skills"])))) == [
        ("removed", HOOK["id"])]
    assert compute_findings(baseline, snapshot("d", agent=section([], report_removed=False))) == []


def listener_snapshot(pid, port):
    """Run the real listener collector on a one-socket table."""
    context = MachineContext(home=Path("/nonexistent-home"), mineru_home=Path("/nonexistent-ws"), project_roots=[], today="d")
    context.processes = {pid: ProcessRecord(pid, 1, "user", "/opt/homebrew/Cellar/tool/1.2.%d/bin/tool" % pid)}
    context.sockets = [SocketRow("tcp4", "*", str(port), "*", "*", "LISTEN", "tool", pid)]
    return snapshot("d", network_listeners=section_of(network_listeners.collect(context), context.home))


def test_pid_ephemeral_port_and_version_changes_produce_no_finding():
    baseline = create_baseline(listener_snapshot(pid=100, port=50001), "2026-01-01")
    assert compute_findings(baseline, listener_snapshot(pid=200, port=61234)) == []
    new_port = compute_findings(baseline, listener_snapshot(pid=200, port=8080))
    assert [(finding["kind"], finding["severity_hint"]) for finding in new_port] == [("added", "high")]


def test_first_seen_status_new_then_pending():
    baseline = create_baseline(snapshot("2026-01-01", agent=section([])), "2026-01-01")
    today = snapshot("2026-01-02", agent=section([HOOK]))
    findings = compute_findings(baseline, today)
    history = annotate_first_seen(findings, {}, "2026-01-02")
    assert findings[0]["status"] == "new"
    again = compute_findings(baseline, today)
    annotate_first_seen(again, history, "2026-01-03")
    assert again[0]["status"] == "pending" and again[0]["first_seen"] == "2026-01-02"


def test_violations_indicators_and_errors_are_reported_and_only_some_approvable():
    violation = make_violation("credential_file_readable_by_others", "~/.netrc", "readable", {"mode": "0644"})
    match = {"indicator_id": "x", "name": "X campaign", "evidence": ["exists: ~/.x"]}
    today = snapshot("d", creds=section([], violations=[violation]), ioc=section([], indicator_matches=[match], errors=["boom 12s"]))
    baseline = create_baseline(snapshot("d0"), "d0")
    findings = compute_findings(baseline, today)
    assert sorted(finding["kind"] for finding in findings) == ["collector_error", "indicator_match", "rule_violation"]
    assert [finding["severity_hint"] for finding in findings if finding["kind"] == "indicator_match"] == ["critical"]
    approve_all = approve_findings(baseline, today, "ok", "d", approve_all=True)
    assert [finding["kind"] for finding in approve_all.approved] == ["rule_violation"]
    by_kind = {finding["kind"]: finding["id"] for finding in findings}
    explicit = approve_findings(baseline, today, "vendor file", "d",
                                requested_ids=[by_kind["indicator_match"], by_kind["collector_error"], "x-unknown"])
    assert [finding["kind"] for finding in explicit.approved] == ["indicator_match"]
    assert explicit.refused == [by_kind["collector_error"]] and explicit.unknown_ids == ["x-unknown"]
    remaining = compute_findings(explicit.baseline, today)
    assert sorted(finding["kind"] for finding in remaining) == ["collector_error", "rule_violation"]


def test_approve_folds_changes_records_note_and_does_not_mutate_input():
    baseline = create_baseline(snapshot("d0", agent=section([SKILL])), "d0")
    today = snapshot("d1", agent=section([HOOK]))
    findings = compute_findings(baseline, today)
    hook_id = [finding["id"] for finding in findings if finding["kind"] == "added"][0]
    outcome = approve_findings(baseline, today, "my own hook", "d1", requested_ids=[hook_id])
    assert HOOK["id"] in outcome.baseline["collectors"]["agent"]
    assert HOOK["id"] not in baseline["collectors"]["agent"]
    assert outcome.baseline["approvals"][-1]["note"] == "my own hook"
    left = compute_findings(outcome.baseline, today)
    assert kinds(left) == [("removed", "skill|example")]
    final = approve_findings(outcome.baseline, today, "uninstalled", "d1", approve_all=True)
    assert compute_findings(final.baseline, today) == []


def test_seed_adds_only_new_complete_collectors_and_never_touches_existing():
    baseline = create_baseline(snapshot("d0", agent=section([SKILL]), broken=section([HOOK], complete=False)), "d0")
    assert sorted(baseline["collectors"]) == ["agent"]
    seeded = seed_missing_collectors(baseline, snapshot("d1", agent=section([HOOK]), broken=section([HOOK]), fresh=section([SKILL])))
    assert seeded == ["broken", "fresh"]
    assert list(baseline["collectors"]["agent"]) == ["skill|example"]
