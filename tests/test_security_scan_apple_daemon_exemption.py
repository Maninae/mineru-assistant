"""Security scan R4: a process is exempt from the network inventories only when its RESOLVED path is under
the Apple system prefixes AND its signature is an Apple platform binary; anything else there is high."""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.collectors import outbound_connections, processes  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.process_inventory import ProcessRecord  # noqa: E402
from security_scan.socket_table import SocketRow  # noqa: E402


def context_with(executable, signer):
    """One process with one outbound connection and a pre-recorded signer."""
    machine = MachineContext(home=Path("/nonexistent"), mineru_home=Path("/nonexistent"), project_roots=[], today="d")
    machine.processes = {5: ProcessRecord(5, 1, "u", executable)}
    machine.sockets = [SocketRow("tcp4", "192.168.1.2", "50000", "203.0.113.9", "443", "ESTABLISHED", "x", 5)]
    machine.signatures.summaries[executable] = signer
    return machine


def network_items(result):
    """Only the network-facing / outbound items (the processes collector also lists missing executables)."""
    return [item for item in result.items if item["id"].startswith(("net-process|", "outbound|"))]


def test_apple_signed_daemon_on_a_system_path_is_exempt():
    assert network_items(processes.collect(context_with("/usr/libexec/rapportd", "apple"))) == []
    assert outbound_connections.collect(context_with("/usr/libexec/rapportd", "apple")).items == []


def test_non_apple_binary_under_a_system_prefix_is_high():
    for collect in (processes.collect, outbound_connections.collect):
        items = network_items(collect(context_with("/usr/libexec/evil-helper", "ad-hoc")))
        assert len(items) == 1 and items[0]["alert"] == "high"


def test_dotdot_out_of_a_system_prefix_is_not_exempt(tmp_path):
    escaped = "/usr/libexec/../../" + str(tmp_path).lstrip("/") + "/evil"
    items = network_items(processes.collect(context_with(escaped, "apple")))
    assert len(items) == 1


def test_firmlink_spelling_of_a_system_path_still_counts():
    assert network_items(processes.collect(context_with("/System/Volumes/Data/usr/libexec/rapportd", "apple"))) == []
