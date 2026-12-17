"""Running processes (pid -> executable path) and code-signature summaries.

Python 3.9 compatible (see config.py).

- `ps -axo pid=,ppid=,user=,comm=` gives the full executable path in `comm` for
  every user's processes without sudo; parsing is split from execution for tests.
- Signature summaries come from `codesign -dv --verbose=2` (it writes to stderr),
  reduced to one of: apple, developer-id:<TEAM>, app-store, ad-hoc, unsigned, unknown.
"""

import re
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional

from security_scan.bounded_io import run_command
from security_scan.config import CODESIGN_DEADLINE_SECONDS, SIP_PROTECTED_DAEMON_PREFIXES
from security_scan.removable_volumes import is_on_removable_volume, resolved_real_path

PS_ARGV = ["/bin/ps", "-axo", "pid=,ppid=,user=,comm="]
CODESIGN_BIN = "/usr/bin/codesign"
TEAM_IDENTIFIER_PATTERN = re.compile(r"^TeamIdentifier=(\S+)", re.MULTILINE)
AUTHORITY_PATTERN = re.compile(r"^Authority=(.+)$", re.MULTILINE)
APPLE_AUTHORITIES = ("Software Signing", "Apple Mac OS Application Signing", "macOS Software Signing")
APP_STORE_AUTHORITY = "Apple Mac OS Application Signing"
# Signer recorded for anything on a removable volume: codesign is never run there.
REMOVABLE_VOLUME_SIGNER = "removable-volume"
VERSIONED_PATH_SEGMENTS = (
    (re.compile(r"/Cellar/([^/]+)/[^/]+/"), r"/Cellar/\1/*/"),
    (re.compile(r"/Versions/\d[^/]*/"), "/Versions/*/"),
    (re.compile(r"/SystemExtensions/[0-9A-Fa-f-]{36}/"), "/SystemExtensions/*/"),
    (re.compile(r"/cpython-\d[^/]*/"), "/cpython-*/"),
)


@dataclass
class ProcessRecord:
    """One `ps` row reduced to what identity needs (pid/ppid are never stored in snapshots)."""

    pid: int
    ppid: int
    user: str
    executable: str


def parse_ps_output(text: str) -> Dict[int, ProcessRecord]:
    """pid -> ProcessRecord from header-less `ps -axo pid=,ppid=,user=,comm=` output."""
    table = {}  # type: Dict[int, ProcessRecord]
    for line in text.splitlines():
        fields = line.split(None, 3)
        if len(fields) < 4 or not fields[0].isdigit() or not fields[1].isdigit():
            continue
        table[int(fields[0])] = ProcessRecord(int(fields[0]), int(fields[1]), fields[2], fields[3].strip())
    return table


def read_process_inventory() -> Dict[int, ProcessRecord]:
    """Run ps under a deadline; raises RuntimeError when ps fails (the caller reports it)."""
    outcome = run_command(PS_ARGV)
    if not outcome.succeeded:
        raise RuntimeError("ps failed: status=%s rc=%s" % (outcome.status, outcome.returncode))
    return parse_ps_output(outcome.stdout)


def summarize_codesign_output(returncode: Optional[int], text: str) -> str:
    """Reduce `codesign -dv --verbose=2` stderr to a signer class.

    - Apple platform binaries carry "TeamIdentifier=not set" with an Apple authority chain.
    - Ad hoc signatures print "Signature=adhoc"; unsigned files make codesign exit 1.
    """
    if "Signature=adhoc" in text:
        return "ad-hoc"
    if returncode not in (0, None) or "code object is not signed" in text:
        return "unsigned"
    authorities = AUTHORITY_PATTERN.findall(text)
    team_match = TEAM_IDENTIFIER_PATTERN.search(text)
    team = team_match.group(1) if team_match else ""
    if authorities and authorities[0].startswith("Developer ID Application"):
        return "developer-id:%s" % team
    if authorities and authorities[0] == APP_STORE_AUTHORITY:
        return "app-store:%s" % team
    if authorities and any(authorities[0].endswith(name) for name in APPLE_AUTHORITIES):
        return "apple"
    if authorities and authorities[0].startswith("Apple Development"):
        return "apple-development:%s" % team
    if team and team != "not":
        return "team:%s" % team
    return "unknown"


class CodeSignatureCache:
    """Memoized signer summaries; one bounded codesign call per distinct path per scan."""

    def __init__(self) -> None:
        self.summaries = {}  # type: Dict[str, str]
        self.lock = threading.Lock()

    def signer_of(self, executable_path: str) -> str:
        """Signer class for a path; "unknown" when codesign timed out or could not run."""
        with self.lock:
            if executable_path in self.summaries:
                return self.summaries[executable_path]
        if not executable_path.startswith("/"):
            summary = "unknown"
        elif is_on_removable_volume(executable_path):
            summary = REMOVABLE_VOLUME_SIGNER
        else:
            outcome = run_command([CODESIGN_BIN, "-dv", "--verbose=2", executable_path], CODESIGN_DEADLINE_SECONDS)
            summary = "unknown" if outcome.status != "ok" else summarize_codesign_output(
                outcome.returncode, outcome.stderr + outcome.stdout)
        with self.lock:
            self.summaries[executable_path] = summary
        return summary


def normalize_executable_for_identity(executable: str) -> str:
    """Executable path with version and install-id segments replaced by `*`.

    Homebrew Cellar versions, framework `Versions/<n>`, system-extension UUID folders,
    and uv `cpython-<version>` folders change on every update; without this a routine
    upgrade would read as one program vanishing and a new one appearing.
    """
    normalized = executable
    for pattern, replacement in VERSIONED_PATH_SEGMENTS:
        normalized = pattern.sub(replacement, normalized)
    return normalized


def system_daemon_status(executable: str, signatures: "CodeSignatureCache") -> str:
    """"exempt" (Apple-signed, resolved path under SIP_PROTECTED_DAEMON_PREFIXES), "suspicious"
    (under those prefixes but not an Apple platform binary), or "ordinary"."""
    real = resolved_real_path(executable) if executable.startswith("/") else None
    if real is None or not (real + "/").startswith(SIP_PROTECTED_DAEMON_PREFIXES):
        return "ordinary"
    return "exempt" if signatures.signer_of(real) == "apple" else "suspicious"


def executables_for_pids(pids: List[int], inventory: Dict[int, ProcessRecord]) -> Dict[int, str]:
    """pid -> executable path for the pids still in the inventory."""
    return {pid: inventory[pid].executable for pid in pids if pid in inventory}
