"""Intent evidence: for each finding in today's raw report, the records that might account for it.

Python 3.9 compatible (see config.py). Plain code, read-only, no model, no network, never runs git.
Run by the trigger after the scan and before the review agent (`SCAN intent-evidence`); the agent
may read its output, never write it.

Three grades, strongest first, each labelled in the output with how it can be forged:
  1. owner word  (evidence_owner_messages): the owner's own message shortly before the change
  2. commit history (evidence_git_history): commits in the window that produced today's bytes
  3. install or system log (evidence_install_records): Homebrew receipts, the install's rendered
     launchd copy, a skill-sync manifest
Verdict per finding, by plain rules. A commit shows WHAT happened, never that the owner asked:
assistant sessions and jobs commit these repositories routinely (`git add -A` included). So:
  - `explained`: a CORROBORATED owner go-ahead (the daemon's ledger) naming the item by its full name,
    AND a record covering the whole change: commit history (automatic backup commits excluded) in an
    ESTABLISHED repository (evidence_repository_registry), or a Homebrew receipt for a newly added package;
  - `partly explained`: any evidence short of that, full commit coverage included (owner word alone,
    the install's launchd copy, and a skill-sync manifest never give more than this);
  - `unexplained`: nothing.
Evidence is gathered only for file-provenance findings (APPLICABLE_SUBJECTS: launchd and hook
scripts, LaunchAgent plists, skills, commands, agent definitions, the user CLAUDE.md, `.pth` hooks,
shell startup files, Homebrew formulae and casks). Everything else, including watch-list matches,
collector errors, critical, baseline-integrity, removed, and rule-violation findings, and machine
state such as privacy grants, listeners, or processes, is `unexplained` with `evidence_applies: false`.
Evidence never approves anything; it only gives the reviewer and the owner something to check.
"""

import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from security_scan.evidence_git_history import (
    COVERAGE_FULL,
    COVERAGE_NONE,
    Deadline,
    WindowHistory,
    changed_files,
    file_coverage,
    find_repository,
    folder_coverage,
    is_regular_file,
    window_history,
)
from security_scan.evidence_git_objects import GitReadError, GitRepository, resolved_local_path
from security_scan.evidence_install_records import (
    homebrew_coverage,
    keg_path_coverage,
    rendered_launchd_coverage,
    sync_manifest_coverage,
)
from security_scan.evidence_owner_messages import OwnerMessage, owner_word_for
from security_scan.evidence_repository_registry import is_established
from security_scan.intent_evidence_text import (
    commit_lines,
    owner_lines,
    plain_lines,
    quoted_free_text,
    suggested_note,
)
from security_scan.removable_volumes import is_on_removable_volume

VERDICT_EXPLAINED = "explained"
VERDICT_PARTLY = "partly explained"
VERDICT_UNEXPLAINED = "unexplained"
GRADE_OWNER = "owner word"
GRADE_COMMIT = "commit history"
GRADE_INSTALL = "install or system log"
GRADE_RANK = {GRADE_OWNER: 1, GRADE_COMMIT: 2, GRADE_INSTALL: 3}
CAVEATS = {
    GRADE_OWNER: ("a message on record, not proof the owner sent it: transcript turns can also come from an "
                  "assistant session (uncorroborated), and any program running as this user can append to the "
                  "daemon's ledger"),
    GRADE_COMMIT: ("a commit may be made by an assistant session, and commit and reflog times are written by whoever "
                   "commits and can be back-dated; this shows today's bytes match a recorded commit, not who asked for it"),
    GRADE_INSTALL: ("written by an installer into files any program running as this user can edit; "
                    "the weakest grade"),
}
NEVER_EXPLAINED_KINDS = ("indicator_match", "collector_error", "removed", "rule_violation")
# (category, subject label) pairs where "which commit or installer wrote these bytes" is the question.
APPLICABLE_SUBJECTS = frozenset({
    ("persistence", "script"),
    ("persistence", "launchd"),
    ("agent_configuration", "script"),
    ("agent_configuration", "skill"),
    ("agent_configuration", "command"),
    ("agent_configuration", "agent"),
    ("agent_configuration", "claude-md"),
    ("python_startup_hooks", "pth"),
    ("shell_startup", "file"),
    ("installed_software", "brew-formula"),
    ("installed_software", "brew-cask"),
})
OWNER_LOOKBACK_SECONDS = 12 * 3600
# A go-ahead that does not name the thing counts only this close before a known change time.
GENERAL_GO_AHEAD_LOOKBACK_SECONDS = 3 * 3600
OWNER_SKEW_SECONDS = 120
# Names that are everyday words never count as naming the thing: "go ahead and update the calendar"
# must not read as approving a planted formula called `update`.
COMMON_TERMS = frozenset("""
main test tests file files data config index init script scripts skill skills readme settings plist json
update upgrade install uninstall approve approved proceed activate apply build deploy release commit push pull merge
sync backup restore resume start stop restart run open close check fix help search find list show view edit write
read docs doc notes note tasks task todo plan review clean reset setup tool tools agent agents command commands
server client app home work daily brief report reports news mail email calendar photos music video
""".split())
SAFE_SUBJECT_NAME = re.compile(r"[A-Za-z0-9@._+ -]{1,120}")


@dataclass
class Target:
    """What on disk (or in an installer's records) a finding is about."""

    kind: str
    name: str
    path: Optional[Path] = None
    approved: Optional[str] = None


def expand_home(text: str, home: Path) -> Path:
    """`~/x` -> `<home>/x` (the report shows the home directory as `~`)."""
    return home / text[2:] if text.startswith("~/") else Path(text)


def target_of(finding: Dict[str, Any], home: Path) -> Optional[Target]:
    """The file, folder, or package a finding is about, or None when no evidence source applies (see APPLICABLE_SUBJECTS)."""
    parts = str(finding.get("subject", "")).split("|")
    label = parts[0]
    if (finding.get("kind") in NEVER_EXPLAINED_KINDS or finding.get("severity_hint") == "critical"
            or (finding.get("category"), label) not in APPLICABLE_SUBJECTS):
        return None
    evidence = finding.get("evidence") or {}
    approved_facts = evidence.get("approved_facts") or {}
    plain_name = len(parts) == 2 and "/" not in parts[1] and parts[1] not in ("", ".", "..")
    if label in ("brew-formula", "brew-cask") and plain_name:
        return Target(kind=label[5:], name=parts[1])
    if label == "skill" and plain_name:
        return Target(kind="folder", name=parts[1], path=home / ".claude" / "skills" / parts[1],
                      approved=approved_facts.get("tree_sha256"))
    if label in ("command", "agent") and plain_name:
        return Target(kind="file", name=parts[1], path=home / ".claude" / (label + "s") / parts[1],
                      approved=approved_facts.get("sha256"))
    if label == "claude-md":
        return Target(kind="file", name="CLAUDE.md", path=home / ".claude" / "CLAUDE.md",
                      approved=approved_facts.get("sha256"))
    if label == "file" and plain_name:
        return Target(kind="file", name=parts[1], path=home / parts[1], approved=approved_facts.get("sha256"))
    if label == "pth":
        locations = (evidence.get("info") or {}).get("example_locations") or []
        if locations:
            return Target(kind="file", name=parts[1] if len(parts) > 1 else "", path=expand_home(str(locations[0]), home))
        return None
    if label in ("script", "launchd") and len(parts) == 2 and (parts[1].startswith("~/") or parts[1].startswith("/")):
        path = expand_home(parts[1], home)
        return Target(kind="file", name=path.name, path=path, approved=approved_facts.get("sha256"))
    return None


def owner_terms(target: Target) -> List[str]:
    """The changed thing's full name (file name with extension, skill, formula, cask), when distinctive.

    Never a stem, a repository name, or "brew": those name many things at once, so an owner message
    about one of them would read as naming an unrelated planted file or package.
    """
    term = target.name
    if len(term) >= 4 and term.lower() not in COMMON_TERMS and SAFE_SUBJECT_NAME.fullmatch(term):
        return [term]
    return []


def verdict_for(commit_coverage: str, install_coverage: str, install_can_explain: bool,
                owner_go_ahead_corroborated: bool, owner_any: bool) -> str:
    """The plain rule in the module docstring."""
    covered = commit_coverage == COVERAGE_FULL or (install_coverage == COVERAGE_FULL and install_can_explain)
    if covered and owner_go_ahead_corroborated:
        return VERDICT_EXPLAINED
    if commit_coverage != COVERAGE_NONE or install_coverage != COVERAGE_NONE or owner_any:
        return VERDICT_PARTLY
    return VERDICT_UNEXPLAINED


class EvidenceContext:
    """Shared state for one run: roots, owner messages, per-repository history, the deadline."""

    def __init__(self, home: Path, mineru_home: Path, repository_roots: List[Path], messages: List[OwnerMessage],
                 deadline: Deadline, window_end: float, registry: Optional[Dict[str, Dict[str, str]]] = None) -> None:
        self.home = home
        self.mineru_home = mineru_home
        self.repository_roots = repository_roots
        self.messages = messages
        self.deadline = deadline
        # Today's scan time (plus a small slack): records dated after it cannot explain what the scan saw.
        self.window_end = window_end
        # Repositories the evidence step recorded on earlier days (empty: nothing is established).
        self.registry = registry or {}
        self.histories = {}  # type: Dict[Tuple[str, float], WindowHistory]
        self.repositories = {}  # type: Dict[str, GitRepository]

    def history(self, repository: GitRepository, window_start: float) -> WindowHistory:
        """Window history, computed once per repository and window start."""
        key = (str(repository.work_tree), window_start)
        if key not in self.histories:
            self.histories[key] = window_history(repository, window_start, self.deadline,
                                                 is_established(self.registry, repository.work_tree, window_start))
        return self.histories[key]


def file_or_folder_evidence(target: Target, context: EvidenceContext, window_start: float,
                            entry: Dict[str, Any]) -> Tuple[str, str, str]:
    """Commit and install evidence for a path target; returns (commit cov, install cov, install can explain)."""
    path = target.path
    resolved = resolved_local_path(path) if path is not None else None
    if path is None or resolved is None or is_on_removable_volume(path):
        entry["gaps"].append("the path is on a removable volume or unknown; not read")
        return COVERAGE_NONE, COVERAGE_NONE, False
    commit_coverage, install_coverage, install_can_explain = COVERAGE_NONE, COVERAGE_NONE, False
    try:
        found = find_repository(resolved if target.kind == "folder" else path, context.repository_roots)
        if found is not None:
            repository, relative = found
            history = context.history(repository, window_start)
            if target.kind == "folder":
                coverage = folder_coverage(repository, history, relative, resolved, target.approved,
                                           ((entry.get("_facts_today") or {}).get("tree_sha256")), window_start,
                                           context.window_end, context.deadline)
            else:
                coverage = file_coverage(repository, history, relative, resolved, target.approved, context.deadline)
    except GitReadError as git_error:
        found = None
        entry["gaps"].append("git repository could not be read: %s" % type(git_error).__name__)
    if found is not None:
        repository_name = repository.work_tree.name
        commit_coverage = coverage.coverage
        if coverage.coverage != COVERAGE_NONE or coverage.lines:
            entry["evidence"].append({
                "grade": GRADE_COMMIT, "coverage": coverage.coverage,
                "lines": plain_lines(["repository %s, file %s" % (repository_name, relative)] + coverage.lines)
                + ["window basis: %s" % history.basis]
                + ["HEAD moved %s (untrusted reflog text): %s" % (when, quoted_free_text(message, 120))
                   for when, message in history.head_moves[-2:]],
                "commits": commit_lines(coverage.commits), "caveat": CAVEATS[GRADE_COMMIT]})
        entry["gaps"] += plain_lines(coverage.gaps)
        if coverage.coverage != COVERAGE_NONE:
            entry["_note_parts"].append(("commit", "", [commit.sha[:7] for commit in coverage.commits[:2]]))
    elif not any(gap.startswith("git repository could not") for gap in entry["gaps"]):
        entry["gaps"].append("not inside a configured git repository")
    install = None
    if target.kind == "folder":
        install = sync_manifest_coverage(resolved, window_start, context.window_end, context.deadline)
    else:
        install = (keg_path_coverage(path, window_start, context.window_end, entry["_kind"])
                   or rendered_launchd_coverage(path, context.mineru_home, window_start))
    if install is not None:
        install_coverage, install_can_explain = install.coverage, install.can_explain
        entry["evidence"].append({"grade": GRADE_INSTALL, "coverage": install.coverage,
                                  "lines": plain_lines(install.lines),
                                  "commits": [], "caveat": CAVEATS[GRADE_INSTALL]})
        entry["gaps"] += plain_lines(install.gaps)
        if install.coverage != COVERAGE_NONE:
            entry["_note_parts"].append(("install", install.note_phrase, []))
    return commit_coverage, install_coverage, install_can_explain


def change_time_of(target: Target, window_start: float, window_end: float, deadline: Deadline) -> Optional[float]:
    """When the change most likely landed: the status-change time inside the window (newest such file for a folder).

    None when unknown, including a file rewritten again after the scan (its earlier time is lost).
    """
    resolved = resolved_local_path(target.path) if target.path is not None else None
    if resolved is None:
        return None
    try:
        if target.kind == "folder":
            inside, _after = changed_files(resolved, window_start, window_end, deadline)
            times = [os.lstat(str(path)).st_ctime for path in inside.values()]
            return max(times) if times else None
        if is_regular_file(target.path):
            changed_at = os.lstat(str(target.path)).st_ctime
            return changed_at if window_start <= changed_at <= window_end else None
    except OSError:
        pass
    return None


def finding_evidence(finding: Dict[str, Any], context: EvidenceContext, window_start: float) -> Dict[str, Any]:
    """The evidence record for one finding (see the module docstring for the rules)."""
    entry = {"id": finding.get("id"), "verdict": VERDICT_UNEXPLAINED, "evidence_applies": True, "evidence": [],
             "gaps": [], "change_time": None, "suggested_note": None,
             "window_start": time.strftime("%Y-%m-%d %H:%M", time.localtime(window_start)),
             "_note_parts": [], "_facts_today": (finding.get("evidence") or {}).get("facts_today"),
             "_kind": finding.get("kind")}
    target = target_of(finding, context.home)
    if target is None:
        entry["evidence_applies"] = False
        entry["gaps"].append("no intent record applies to this kind of finding; it is never explained by evidence")
        return entry
    commit_coverage, install_coverage, install_can_explain = COVERAGE_NONE, COVERAGE_NONE, False
    change_time = change_time_of(target, window_start, context.window_end, context.deadline)
    if target.kind in ("formula", "cask"):
        install = homebrew_coverage(target.kind, target.name, window_start, context.window_end, finding.get("kind"))
        install_coverage, install_can_explain = install.coverage, install.can_explain
        change_time = install.change_time or change_time
        if install.lines:
            entry["evidence"].append({"grade": GRADE_INSTALL, "coverage": install.coverage,
                                      "lines": plain_lines(install.lines),
                                      "commits": [], "caveat": CAVEATS[GRADE_INSTALL]})
            if install.coverage != COVERAGE_NONE:
                entry["_note_parts"].append(("install", install.note_phrase, []))
        entry["gaps"] += plain_lines(install.gaps)
    else:
        commit_coverage, install_coverage, install_can_explain = file_or_folder_evidence(target, context, window_start, entry)
    if change_time is not None:
        entry["change_time"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(change_time))
    matches, skipped = owner_word_for(context.messages, owner_terms(target),
                                      change_time if change_time is not None else context.window_end,
                                      OWNER_LOOKBACK_SECONDS,
                                      GENERAL_GO_AHEAD_LOOKBACK_SECONDS if change_time is not None else 0,
                                      OWNER_SKEW_SECONDS)
    if matches:
        entry["evidence"].insert(0, {"grade": GRADE_OWNER, "coverage": "context", "lines": owner_lines(matches),
                                     "commits": [], "caveat": CAVEATS[GRADE_OWNER]})
    if skipped:
        entry["gaps"].append("%d owner message(s) near the change were skipped: they looked like they held a secret "
                             "or a personal number" % skipped)
    corroborated_go_ahead = any(match.specific and match.approves and match.message.corroborated for match in matches)
    entry["verdict"] = verdict_for(commit_coverage, install_coverage, install_can_explain, corroborated_go_ahead,
                                   bool(matches))
    if entry["verdict"] == VERDICT_EXPLAINED:
        entry["suggested_note"] = suggested_note(entry["_note_parts"], corroborated_go_ahead,
                                                 change_time if change_time is not None else context.window_end)
    return entry


def window_start_for(finding: Dict[str, Any], snapshot_times: Dict[str, float], today: str) -> float:
    """The scan before the finding was first seen (its snapshot's write time), else midnight of the day before."""
    first_seen = str(finding.get("first_seen") or today)
    earlier = [date_text for date_text in snapshot_times if date_text < first_seen]
    if earlier:
        return snapshot_times[max(earlier)]
    return time.mktime(time.strptime(first_seen, "%Y-%m-%d")) - 24 * 3600


def public_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """The entry without working fields, evidence strongest grade first."""
    entry["evidence"].sort(key=lambda item: GRADE_RANK[item["grade"]])
    return {key: value for key, value in entry.items() if not key.startswith("_")}


def build_findings_evidence(report: Dict[str, Any], context: EvidenceContext, snapshot_times: Dict[str, float],
                            today: str) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Evidence for every finding in the report; a failure in one finding is recorded on it, never fatal."""
    entries = []  # type: List[Dict[str, Any]]
    errors = []  # type: List[str]
    for finding in report.get("findings", []):
        try:
            context.deadline.check()
            entry = finding_evidence(finding, context, window_start_for(finding, snapshot_times, today))
        except Exception as lookup_error:  # noqa: BLE001 (isolation boundary: one hostile record must not end the run)
            entry = {"id": finding.get("id"), "verdict": VERDICT_UNEXPLAINED, "evidence_applies": True,
                     "evidence": [], "gaps": ["evidence lookup failed: %s" % type(lookup_error).__name__],
                     "change_time": None, "suggested_note": None}
            errors.append(type(lookup_error).__name__)
        entries.append(public_entry(entry))
    order = {VERDICT_UNEXPLAINED: 0, VERDICT_PARTLY: 1, VERDICT_EXPLAINED: 2}
    entries.sort(key=lambda entry: order[entry["verdict"]])
    return entries, errors
