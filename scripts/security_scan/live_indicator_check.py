"""`check-indicators [--only-new-since DATE]`: evaluate the watch list against the machine right now.

Python 3.9 compatible (see config.py).

Lets the review agent test a watch-list entry it just added without hand-writing a shell
check from research text. It gathers only what the check types need (process table,
sockets, project walk, then the listener / persistence / SSH / git-remote collectors),
under the same deadlines as a scan, evaluates the selected entries, and returns sanitized
lines: `<indicator-id>: MATCH` with evidence, `<indicator-id>: no match`, and any errors.
An unusable workspace watch list falls back to the engine's seed list (said in the output).
"""

import re
from typing import List

from security_scan.collector_runner import run_collector
from security_scan.collectors import git_remotes, network_listeners, persistence, ssh_remote_access
from security_scan.collectors.known_bad_indicators import evaluate_entries, load_indicator_entries
from security_scan.config import COLLECTOR_DEADLINE_SECONDS, INDICATORS_TEMPLATE
from security_scan.machine_context import MachineContext
from security_scan.untrusted_text import clean_untrusted
from security_scan.workspace_files import WorkspacePaths

ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SUPPORTING_COLLECTORS = (
    ("network_listeners", network_listeners.collect),
    ("persistence", persistence.collect),
    ("ssh_remote_access", ssh_remote_access.collect),
    ("git_remotes", git_remotes.collect),
)


def is_iso_date(text: str) -> bool:
    """True for a YYYY-MM-DD string (the only accepted --only-new-since value)."""
    return bool(ISO_DATE.match(text or ""))


def check_indicators_now(paths: WorkspacePaths, context: MachineContext, max_depth: int, since: str,
                         build_context) -> List[str]:
    """Sanitized result lines for every watch-list entry added on or after `since` ("" = all)."""
    lines = []  # type: List[str]
    entries, error = load_indicator_entries(paths.indicators_file)
    if error:
        lines.append("workspace watch list unusable (%s); using the engine seed list" % error)
        entries, error = load_indicator_entries(INDICATORS_TEMPLATE)
        if error:
            return [clean_untrusted("no watch list could be loaded: %s" % error)]
    selected = [entry for entry in entries if isinstance(entry, dict) and str(entry.get("added", "")) >= since]
    build_context(context, max_depth)
    for name, collect in SUPPORTING_COLLECTORS:
        context.results[name] = run_collector(name, lambda collect=collect: collect(context), COLLECTOR_DEADLINE_SECONDS)
    result = evaluate_entries(selected, context)
    matched = {match["indicator_id"]: match for match in result.indicator_matches}
    for entry in selected:
        identifier = str(entry.get("id", "?"))
        match = matched.get(identifier)
        if match:
            lines.append("%s: MATCH (%s): %s" % (identifier, entry.get("name", ""), "; ".join(match["evidence"])))
        else:
            lines.append("%s: no match" % identifier)
    lines += ["error: %s" % problem for problem in result.errors]
    lines.append("%d indicators checked (added on or after %s)" % (len(selected), since or "any date"))
    return [clean_untrusted(line, 600) for line in lines]
