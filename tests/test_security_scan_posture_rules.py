"""Security scan S1: known-bad posture is a rule violation from the first scan, never baselined silently."""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from health_watchdog.subprocess_deadline import CommandOutcome  # noqa: E402
from security_scan.collectors import network_listeners, platform_posture, public_exposure, tailscale_state  # noqa: E402
from security_scan.machine_context import MachineContext  # noqa: E402
from security_scan.model import CollectorResult, make_item  # noqa: E402
from security_scan.process_inventory import ProcessRecord  # noqa: E402
from security_scan.socket_table import SocketRow  # noqa: E402

OUTPUTS = {
    "csrutil": "System Integrity Protection status: disabled.",
    "spctl": "assessments disabled",
    "fdesetup": "FileVault is Off.",
    "--getglobalstate": "Firewall is disabled. (State = 0)",
    "--getstealthmode": "Firewall stealth mode is off",
    "sw_vers": "ProductVersion:\t26.0\nBuildVersion:\t25A1\n",
    "GroupMembership": "GroupMembership: root someone ghostadmin",
    "-list": "_mbsetupuser\nroot\nsomeone\n",
}


def fake_run(argv, *args, **kwargs):
    """Return canned output keyed by a distinctive argument."""
    for key, text in OUTPUTS.items():
        if any(key in str(argument) for argument in argv):
            return CommandOutcome(argv=argv, status="ok", returncode=0, stdout=text)
    return CommandOutcome(argv=argv, status="ok", returncode=0, stdout="")


def context():
    """An empty context."""
    return MachineContext(home=Path("/nonexistent"), mineru_home=Path("/nonexistent"), project_roots=[], today="d")


def rules(result):
    """{rule: severity} of a collector result's violations."""
    return {violation["rule"]: violation["severity_hint"] for violation in result.violations}


def test_protections_off_accounts_and_admin_without_record(monkeypatch):
    monkeypatch.setattr(platform_posture, "run_command", fake_run)
    monkeypatch.setattr(platform_posture, "read_loginwindow_preferences",
                        lambda: {"autoLoginUser": "someone", "GuestEnabled": True})
    found = rules(platform_posture.collect(context()))
    for rule in ("sip_off", "gatekeeper_off", "filevault_off", "firewall_off", "auto_login_enabled",
                 "guest_account_enabled", "admin_member_without_user_record"):
        assert found.get(rule) == "high", rule
    assert found["firewall_stealth_mode_off"] == "review"


def test_exposed_remote_and_dev_services(monkeypatch):
    machine = context()
    machine.processes = {9: ProcessRecord(9, 1, "u", "/opt/tool")}
    machine.sockets = [
        SocketRow("tcp4", "*", "5555", "*", "*", "LISTEN", "adb", 9),
        SocketRow("tcp4", "100.101.102.103", "22", "*", "*", "LISTEN", "sshd", 9),
        SocketRow("tcp4", "127.0.0.1", "11434", "*", "*", "LISTEN", "ollama", 9),
        SocketRow("tcp6", "*", "8080", "*", "*", "LISTEN", "dev", 9),
    ]
    violations = network_listeners.collect(machine).violations
    assert sorted(violation["subject"] for violation in violations if violation["rule"] == "exposed_service_port") == [
        "tcp|5555", "tcp|8080"]


def test_any_listener_answering_on_global_ipv6_is_a_violation(monkeypatch):
    machine = context()
    machine.results["network_listeners"] = CollectorResult(items=[make_item(
        "tcp|/x|7000|lan-or-all-interfaces", "netstat",
        {"protocol": "tcp", "executable": "/x", "port": "7000", "scope": "lan-or-all-interfaces"})])
    monkeypatch.setattr(public_exposure, "run_command", lambda argv, *a, **k: CommandOutcome(
        argv=argv, status="ok", returncode=0, stdout="en0:\n\tinet6 2600:1700::1 prefixlen 64 autoconf secured\n"))
    monkeypatch.setattr(public_exposure, "port_answers", lambda address, port: True)
    assert rules(public_exposure.collect(machine)) == {"port_answers_on_global_address": "high"}


def test_tailscale_funnel_and_node_443():
    result = CollectorResult()
    tailscale_state.add_serve_items({"TCP": {"443": {"HTTPS": True}}, "AllowFunnel": {"node.example.ts.net:443": True}}, result)
    assert rules(result) == {"tailscale_node_serve_on_443": "high", "tailscale_funnel_enabled": "high"}
