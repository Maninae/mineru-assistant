"""Collector: evaluate the watch list (`security/indicators.json`) against this Mac.

Python 3.9 compatible (see config.py). Runs LAST, so checks that read other
collectors' items (labels, listeners, keys, remotes) see today's data.

File shape: {"indicators": [entry, ...]} or a bare list of entries. Each entry:
  {"id", "name", "added" (YYYY-MM-DD), "source_url", "notes", "checks": [{"type": ...}]}
An entry matches when ANY of its checks matches. Malformed entries and unknown
check types are collector errors (named by indicator id), never a crash, and the
other indicators still run.
"""

import json
from pathlib import Path
from typing import Any, List, Tuple

from security_scan.bounded_io import read_text_in_process
from security_scan.indicator_checks import IndicatorCheckError, evaluate_check
from security_scan.machine_context import MachineContext
from security_scan.config import INDICATORS_TEMPLATE
from security_scan.model import CollectorResult, SeverityHint, make_violation

REQUIRED_ENTRY_FIELDS = ("id", "name", "checks")


def load_indicator_entries(path: Path) -> Tuple[List[Any], str]:
    """(entries, error) from the indicators file; a missing or broken file is an error, not a crash."""
    try:
        document = json.loads(read_text_in_process(path, max_bytes=4 * 1024 * 1024))
    except (OSError, ValueError) as load_error:
        return [], "cannot load %s: %s" % (path.name, load_error)
    entries = document.get("indicators") if isinstance(document, dict) else document
    if not isinstance(entries, list):
        return [], "%s: expected a list of indicators" % path.name
    return entries, ""


def evaluate_entries(entries: List[Any], context: MachineContext) -> CollectorResult:
    """Run every check of every entry; one match record per matching entry."""
    result = CollectorResult()
    for position, entry in enumerate(entries):
        if not isinstance(entry, dict) or any(not entry.get(name) for name in REQUIRED_ENTRY_FIELDS):
            result.errors.append("indicator #%d is missing one of %s" % (position, ", ".join(REQUIRED_ENTRY_FIELDS)))
            continue
        evidence = []  # type: List[str]
        for check in entry["checks"] if isinstance(entry["checks"], list) else []:
            try:
                evidence.extend(evaluate_check(check, context))
            except IndicatorCheckError as check_error:
                result.errors.append("indicator %s: %s" % (entry["id"], check_error))
            except OSError as io_error:
                result.errors.append("indicator %s: %s" % (entry["id"], io_error))
        if evidence:
            result.indicator_matches.append({
                "indicator_id": str(entry["id"]), "name": str(entry["name"]),
                "source_url": str(entry.get("source_url", "")), "added": str(entry.get("added", "")),
                "evidence": sorted(set(evidence))[:20],
            })
    result.notes.append("%d indicators evaluated" % len(entries))
    return result


def make_collector(indicators_path: Path, fallback_path: Path = INDICATORS_TEMPLATE):
    """Bind the watch-list path (and the engine seed used when it is unusable) into collect(context).

    An unusable workspace watch list is a CRITICAL violation (scoped to today, so accepting it
    once never hides a later loss); the engine's seed list is then evaluated from memory and
    nothing is written back to the workspace (re-seeding is `init`'s job only).
    """

    def collect(context: MachineContext) -> CollectorResult:
        """Load the watch list (or fall back to the seed in memory) and evaluate it."""
        entries, error = load_indicator_entries(indicators_path)
        if not error:
            return evaluate_entries(entries, context)
        fallback_entries, fallback_error = load_indicator_entries(fallback_path)
        result = evaluate_entries(fallback_entries, context) if not fallback_error else CollectorResult(complete=False)
        result.violations.append(make_violation(
            "watch_list_unusable", context.today,
            "The watch list security/indicators.json is unusable (%s); checked the engine seed list instead" % error,
            {"problem": error, "fallback": "engine seed list" if not fallback_error else fallback_error},
            SeverityHint.CRITICAL))
        result.notes.append("workspace watch list unusable; evaluated the engine seed list from memory"
                            if not fallback_error else "no watch list could be loaded")
        return result

    return collect
