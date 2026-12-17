"""Collector: macOS protection settings and accounts (SIP, Gatekeeper, FileVault, firewall, ...).

Python 3.9 compatible (see config.py).

One item per setting, id `posture|<name>`, fact = normalized value. A setting whose
current value is "off" is marked `high`, so a protection turning off is a `high`
`changed` finding (turning one ON is `review`). Every command here answers without
a password prompt; `systemsetup` and prompting `profiles` variants are never used.
"""

import plistlib
import re
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from security_scan.bounded_io import describe_failure, run_command
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, make_item

FIREWALL_BIN = "/usr/libexec/ApplicationFirewall/socketfilterfw"
LOGINWINDOW_PLIST = Path("/Library/Preferences/com.apple.loginwindow.plist")
XPROTECT_INFO_PLISTS = (
    Path("/Library/Apple/System/Library/CoreServices/XProtect.bundle/Contents/Info.plist"),
    Path("/Library/Apple/System/Library/CoreServices/XProtect.app/Contents/Info.plist"),
)
ON, OFF = "on", "off"


def parse_on_off(text: str, on_markers: Tuple[str, ...], off_markers: Tuple[str, ...]) -> str:
    """"on" / "off" / "unknown:<first line>" from a status command's output (case-insensitive)."""
    lowered = text.lower()
    if any(marker in lowered for marker in off_markers):
        return OFF
    if any(marker in lowered for marker in on_markers):
        return ON
    return "unknown:%s" % (text.strip().splitlines() or [""])[0][:80]


# name -> (argv, parser). Off markers are checked first ("disabled" contains "enabled").
ON_OFF_PROBES = {
    "sip": (["/usr/bin/csrutil", "status"], lambda text: parse_on_off(text, ("enabled",), ("disabled",))),
    "gatekeeper": (["/usr/sbin/spctl", "--status"], lambda text: parse_on_off(text, ("assessments enabled",), ("disabled",))),
    "filevault": (["/usr/bin/fdesetup", "status"], lambda text: parse_on_off(text, ("filevault is on",), ("filevault is off",))),
    "firewall": ([FIREWALL_BIN, "--getglobalstate"], lambda text: parse_on_off(text, ("enabled", "state = 1", "state = 2"), ("disabled", "state = 0"))),
    "firewall_stealth_mode": ([FIREWALL_BIN, "--getstealthmode"], lambda text: parse_on_off(text, (" on", "enabled"), (" off", "disabled"))),
}  # type: Dict[str, Tuple[List[str], Callable[[str], str]]]


def parse_sw_vers(text: str) -> Dict[str, str]:
    """{"ProductVersion": ..., "BuildVersion": ...} from `sw_vers`."""
    values = {}  # type: Dict[str, str]
    for line in text.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            values[key.strip()] = value.strip()
    return values


def parse_admin_members(text: str) -> List[str]:
    """Members from `dscl . -read /Groups/admin GroupMembership`."""
    match = re.search(r"GroupMembership:\s*(.*)", text)
    return sorted(match.group(1).split()) if match else []


def read_loginwindow_preferences() -> Dict[str, object]:
    """The system loginwindow plist (world-readable); {} when absent or unreadable."""
    try:
        with open(LOGINWINDOW_PLIST, "rb") as handle:
            loaded = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def read_xprotect_version() -> Optional[str]:
    """XProtect data version from its bundle Info.plist, or None."""
    for info_path in XPROTECT_INFO_PLISTS:
        try:
            with open(info_path, "rb") as handle:
                return str(plistlib.load(handle).get("CFBundleShortVersionString", ""))
        except (OSError, plistlib.InvalidFileException, ValueError):
            continue
    return None


def collect(context: MachineContext) -> CollectorResult:
    """All posture settings; each failed probe is its own error and failed source."""
    result = CollectorResult()
    for name, (argv, parse) in sorted(ON_OFF_PROBES.items()):
        outcome = run_command(argv)
        if outcome.status != "ok":
            result.errors.append("%s: %s" % (name, describe_failure(outcome)))
            result.failed_sources.append(name)
            continue
        value = parse(outcome.stdout + outcome.stderr)
        result.items.append(make_item("posture|%s" % name, name, facts={"value": value}, alert_high=value != ON))
    versions = run_command(["/usr/bin/sw_vers"])
    if versions.succeeded:
        parsed = parse_sw_vers(versions.stdout)
        result.items.append(make_item("posture|macos", "macos", facts={"version": parsed.get("ProductVersion", "")},
                                      info={"build": parsed.get("BuildVersion", "")}))
    else:
        result.errors.append("sw_vers: %s" % describe_failure(versions))
    admins = run_command(["/usr/bin/dscl", ".", "-read", "/Groups/admin", "GroupMembership"])
    if admins.succeeded:
        result.items.append(make_item("posture|admin_members", "admins",
                                      facts={"members": parse_admin_members(admins.stdout)}, alert_high=True))
    else:
        result.errors.append("admin group: %s" % describe_failure(admins))
        result.failed_sources.append("admins")
    loginwindow = read_loginwindow_preferences()
    auto_login = str(loginwindow.get("autoLoginUser", "")) or OFF
    result.items.append(make_item("posture|auto_login", "loginwindow",
                                  facts={"value": OFF if auto_login == OFF else "on:%s" % auto_login},
                                  alert_high=auto_login != OFF))
    guest_enabled = bool(loginwindow.get("GuestEnabled", False))
    result.items.append(make_item("posture|guest_account", "loginwindow",
                                  facts={"value": ON if guest_enabled else OFF}, alert_high=guest_enabled))
    xprotect_version = read_xprotect_version()
    if xprotect_version:
        result.items.append(make_item("posture|xprotect", "xprotect", facts={"present": True},
                                      info={"version": xprotect_version}))
    else:
        result.notes.append("XProtect version not found at the known bundle paths")
    return result
