"""Security scan: Apple daemons under SIP-protected paths do not churn the observational network collectors,
while user-reachable binaries such as /usr/bin/curl still do."""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.collectors import outbound_connections, processes  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.process_inventory import ProcessRecord  # noqa: E402
from security_scan.socket_table import SocketRow  # noqa: E402


def context_with(executable):
    """One process with one established outbound connection."""
    machine = MachineContext(home=Path("/nonexistent"), mineru_home=Path("/nonexistent"), project_roots=[], today="d")
    machine.processes = {5: ProcessRecord(5, 1, "u", executable)}
    machine.sockets = [SocketRow("tcp4", "192.168.1.2", "50000", "203.0.113.9", "443", "ESTABLISHED", "x", 5)]
    machine.signatures.summaries[executable] = "apple"
    return machine


def test_sip_protected_apple_daemons_are_not_items():
    for executable in ("/System/Library/CoreServices/UniversalControl.app/Contents/MacOS/UniversalControl",
                       "/usr/libexec/rapportd"):
        assert outbound_connections.collect(context_with(executable)).items == []
        assert processes.collect(context_with(executable)).items == []


def test_command_line_tools_still_count():
    assert len(outbound_connections.collect(context_with("/usr/bin/curl")).items) == 1
    assert len(processes.collect(context_with("/usr/bin/curl")).items) == 1
