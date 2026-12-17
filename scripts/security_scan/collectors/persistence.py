"""Collector: things that start code automatically (launchd plists, cron, helpers, system extensions).

Python 3.9 compatible (see config.py).

Sources and identities:
  - launchd plists in ~/Library/LaunchAgents, /Library/LaunchAgents, /Library/LaunchDaemons:
    `launchd|<dir>|<label>`; facts = program arguments, RunAtLoad, KeepAlive, plist sha256.
    A `com.apple.*` label in the USER LaunchAgents dir is a rule violation (Apple never
    puts its agents there; two current macOS backdoors do).
  - `crontab -l`: one item per non-comment line.
  - /Library/PrivilegedHelperTools: one item per file, sha256.
  - `systemextensionsctl list`: one item per team id + bundle id.
Every item here is `high` when new or changed. Login/background items are NOT
collected: the only listing tool (`sfltool dumpbtm`) asks for an admin password.
"""

import json
import plistlib
import re
from pathlib import Path
from typing import Any, Dict, List, Tuple

from security_scan.bounded_io import (
    ExecutableHashTimeout,
    describe_failure,
    display_path,
    run_command,
    sha256_of_executable,
    sha256_of_file,
)
from security_scan.config import HOME
from security_scan.machine_context import MachineContext
from security_scan.removable_volumes import is_on_removable_volume, safe_is_dir, safe_is_file
from security_scan.model import CollectorResult, SeverityHint, make_item, make_violation
from security_scan.referenced_scripts import add_script_items, local_files_in_argv
from security_scan.redaction import redact_argv, redact_named_value, redact_with_digest, value_digest

LAUNCHD_DIRECTORIES = {
    "user-agents": HOME / "Library" / "LaunchAgents",
    "system-agents": Path("/Library/LaunchAgents"),
    "system-daemons": Path("/Library/LaunchDaemons"),
}  # type: Dict[str, Path]
PRIVILEGED_HELPERS_DIRECTORY = Path("/Library/PrivilegedHelperTools")
CRONTAB_ARGV = ["/usr/bin/crontab", "-l"]
SYSTEM_EXTENSIONS_ARGV = ["/usr/bin/systemextensionsctl", "list"]
SYSTEM_EXTENSION_ROW = re.compile(r"^\s*[*\s]\s+[*\s]\s+(\S+)\s+(\S+)\s+\(([^)]*)\)\s+(.+?)\s+\[([^\]]*)\]\s*$")
APPLE_LABEL_PREFIX = "com.apple."
NO_CRONTAB_MARKER = "no crontab"
NOT_COLLECTED_NOTE = "login/background items not collected: `sfltool dumpbtm` needs an admin password prompt"


def summarize_launchd_plist(plist: Dict[str, Any]) -> Dict[str, Any]:
    """The comparable facts of one parsed plist, with arguments and env values redacted.

    The digests of the raw arguments/environment keep a changed secret detectable.
    """
    arguments = [str(argument) for argument in plist.get("ProgramArguments", []) or []]
    if not arguments and plist.get("Program"):
        arguments = [str(plist["Program"])]
    keepalive = plist.get("KeepAlive", False)
    environment = plist.get("EnvironmentVariables") if isinstance(plist.get("EnvironmentVariables"), dict) else {}
    summary = {
        "label": str(plist.get("Label", "")),
        "program_arguments": redact_argv(arguments),
        "arguments_sha256": value_digest(json.dumps(arguments)),
        "run_at_load": bool(plist.get("RunAtLoad", False)),
        "keep_alive": bool(keepalive) if not isinstance(keepalive, dict) else "conditional",
    }  # type: Dict[str, Any]
    if environment:
        summary["environment"] = {str(key): redact_named_value(str(key), str(value)) for key, value in sorted(environment.items())}
        summary["environment_sha256"] = value_digest(json.dumps(environment, sort_keys=True, default=str))
    return summary


def collect_launchd(result: CollectorResult) -> None:
    """One item per plist file in the three launchd directories (identity = file path).

    Violations: an Apple-style label in the USER LaunchAgents dir, and any label used by two
    or more plist files (a second plist can shadow a trusted job under the same name).
    """
    plists_by_label = {}  # type: Dict[str, List[str]]
    for directory_kind, directory in LAUNCHD_DIRECTORIES.items():
        if not safe_is_dir(directory):
            continue
        try:
            plist_paths = sorted(directory.glob("*.plist"))
        except OSError as list_error:
            result.errors.append("cannot list %s: %s" % (directory, list_error))
            result.failed_sources.append(directory_kind)
            continue
        for plist_path in plist_paths:
            raw_plist = {}  # type: Dict[str, Any]
            try:
                digest = sha256_of_file(plist_path)
                with open(plist_path, "rb") as handle:
                    raw_plist = plistlib.load(handle)
                summary = summarize_launchd_plist(raw_plist)
            except (OSError, plistlib.InvalidFileException, ValueError) as read_error:
                summary = {"label": plist_path.stem, "unreadable": type(read_error).__name__}
                digest = "unreadable"
            add_launchd_script_items(raw_plist, result)
            label = summary.get("label") or plist_path.stem
            summary["plist_sha256"] = digest
            result.items.append(make_item(
                "launchd|%s" % display_path(plist_path), directory_kind, facts=summary,
                info={"path": display_path(plist_path)}, alert_high=True))
            plists_by_label.setdefault(label, []).append(display_path(plist_path))
            program = (summary.get("program_arguments") or [""])[0]
            if program.startswith("/") and is_on_removable_volume(program):
                result.violations.append(make_violation(
                    "launchd_program_on_removable_volume", display_path(plist_path),
                    "launchd job %s runs a program on a removable volume" % label,
                    {"path": display_path(plist_path), "program": program}, SeverityHint.REVIEW))
            if directory_kind == "user-agents" and label.startswith(APPLE_LABEL_PREFIX):
                result.violations.append(make_violation(
                    "apple_label_in_user_launch_agents", label,
                    "LaunchAgent with an Apple-style label `%s` in the user LaunchAgents folder" % label,
                    {"path": display_path(plist_path), "program_arguments": summary.get("program_arguments")}))
    for label, plist_paths in sorted(plists_by_label.items()):
        if len(plist_paths) > 1:
            result.violations.append(make_violation(
                "duplicate_launchd_label", label,
                "%d launchd plists share the label %s" % (len(plist_paths), label), {"plists": sorted(plist_paths)}))


def add_launchd_script_items(raw_plist: Dict[str, Any], result: CollectorResult) -> None:
    """Hash the program and interpreter script a plist runs (`review` when they change)."""
    if not isinstance(raw_plist, dict):
        return
    arguments = [str(argument) for argument in raw_plist.get("ProgramArguments", []) or []]
    if not arguments and raw_plist.get("Program"):
        arguments = [str(raw_plist["Program"])]
    working_directory = raw_plist.get("WorkingDirectory")
    base = Path(str(working_directory)) if working_directory else None
    add_script_items(local_files_in_argv(arguments, base), "launchd-scripts", False, result)


def parse_crontab_entries(text: str) -> List[Tuple[str, str]]:
    """(redacted line, digest of the original) for each non-empty, non-comment crontab line."""
    return [redact_with_digest(line.strip()) for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")]


def parse_crontab_lines(text: str) -> List[str]:
    """Redacted crontab lines (display form)."""
    return [redacted for redacted, _digest in parse_crontab_entries(text)]


def collect_crontab(result: CollectorResult) -> None:
    """One item per active crontab line; "no crontab for <user>" is simply empty."""
    outcome = run_command(CRONTAB_ARGV)
    if outcome.status != "ok":
        result.errors.append("crontab: %s" % describe_failure(outcome))
        result.failed_sources.append("crontab")
        return
    if outcome.returncode != 0 and NO_CRONTAB_MARKER not in outcome.stderr:
        result.errors.append("crontab: %s" % describe_failure(outcome))
        result.failed_sources.append("crontab")
        return
    for line, digest in parse_crontab_entries(outcome.stdout):
        result.items.append(make_item("cron|%s" % digest, "crontab", facts={"line": line, "line_sha256": digest},
                                      alert_high=True))


def collect_privileged_helpers(result: CollectorResult) -> None:
    """One item per file in /Library/PrivilegedHelperTools (root-run helpers installed by apps)."""
    if not safe_is_dir(PRIVILEGED_HELPERS_DIRECTORY):
        return
    for helper_path in sorted(PRIVILEGED_HELPERS_DIRECTORY.iterdir()):
        try:
            digest = sha256_of_executable(helper_path) if safe_is_file(helper_path) else "not-a-file"
        except ExecutableHashTimeout as timeout_error:
            # Out of time is never a pass: a collector error raises the trigger's attention line.
            result.errors.append("privileged helper %s: %s" % (helper_path.name, timeout_error))
            continue
        except OSError as read_error:
            digest = "unreadable:%s" % type(read_error).__name__
        result.items.append(make_item(
            "helper|%s" % helper_path.name, "privileged-helpers", facts={"sha256": digest}, alert_high=True))


def parse_system_extensions(text: str) -> List[Dict[str, str]]:
    """Rows of `systemextensionsctl list`: team id, bundle id, version, name, state."""
    rows = []  # type: List[Dict[str, str]]
    for line in text.splitlines():
        match = SYSTEM_EXTENSION_ROW.match(line)
        if match:
            rows.append({"team_id": match.group(1), "bundle_id": match.group(2), "version": match.group(3),
                         "name": match.group(4), "state": match.group(5)})
    return rows


def collect_system_extensions(result: CollectorResult) -> None:
    """One item per system extension (identity = team + bundle id; version is info only)."""
    outcome = run_command(SYSTEM_EXTENSIONS_ARGV)
    if not outcome.succeeded:
        result.errors.append("systemextensionsctl: %s" % describe_failure(outcome))
        result.failed_sources.append("system-extensions")
        return
    for row in parse_system_extensions(outcome.stdout):
        result.items.append(make_item(
            "sysext|%s|%s" % (row["team_id"], row["bundle_id"]), "system-extensions",
            facts={"state": row["state"]}, info={"version": row["version"], "name": row["name"]}, alert_high=True))


def collect(context: MachineContext) -> CollectorResult:
    """All persistence sources; one failing source never hides the others."""
    result = CollectorResult(notes=[NOT_COLLECTED_NOTE])
    sources_by_step = (
        (collect_launchd, list(LAUNCHD_DIRECTORIES)),
        (collect_crontab, ["crontab"]),
        (collect_privileged_helpers, ["privileged-helpers"]),
        (collect_system_extensions, ["system-extensions"]),
    )
    for collect_source, source_names in sources_by_step:
        try:
            collect_source(result)
        except OSError as source_error:
            result.errors.append("%s: %s" % (collect_source.__name__, source_error))
            result.failed_sources.extend(source_names)
    return result
