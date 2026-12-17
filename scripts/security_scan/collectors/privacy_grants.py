"""Collector: privacy permission grants (TCC) for the sensitive services.

Python 3.9 compatible (see config.py).

Reads the user and system TCC databases with a bounded `/usr/bin/sqlite3 -readonly`.
Without Full Disk Access the read fails (or, on a machine with a wedged tccd, hangs
until the deadline); either way it is a collector error, never a hang. The scheduled
job runs under /bin/bash, which is what carries the Full Disk Access grant.

Identity = database + service + client (+ automation target); fact = allowed or not.
A new allowed grant for Full Disk Access, Accessibility, Screen Recording, or Input
Monitoring is `high`.
"""

from pathlib import Path
from typing import Dict, List

from security_scan.bounded_io import describe_failure, run_command
from security_scan.config import SQLITE_DEADLINE_SECONDS
from security_scan.machine_context import MachineContext
from security_scan.model import CollectorResult, make_item

SQLITE_BIN = "/usr/bin/sqlite3"
SYSTEM_TCC_DATABASE = Path("/Library/Application Support/com.apple.TCC/TCC.db")
FIELD_SEPARATOR = "\x1f"
SERVICE_NAMES = {
    "kTCCServiceSystemPolicyAllFiles": "full_disk_access",
    "kTCCServiceAccessibility": "accessibility",
    "kTCCServiceScreenCapture": "screen_recording",
    "kTCCServiceListenEvent": "input_monitoring",
    "kTCCServicePostEvent": "post_events",
    "kTCCServiceAppleEvents": "automation",
    "kTCCServiceSystemPolicyRemovableVolumes": "removable_volumes",
    "kTCCServiceSystemPolicyNetworkVolumes": "network_volumes",
    "kTCCServiceDeveloperTool": "developer_tool",
}  # type: Dict[str, str]
HIGH_RISK_SERVICES = frozenset({"full_disk_access", "accessibility", "screen_recording", "input_monitoring", "post_events"})
AUTH_VALUE_NAMES = {"0": "denied", "1": "unknown", "2": "allowed", "3": "limited"}


def build_query() -> str:
    """SELECT for the sensitive services, one row per grant, fields joined by FIELD_SEPARATOR."""
    services = ", ".join("'%s'" % service for service in sorted(SERVICE_NAMES))
    return ("SELECT service, client, auth_value, last_modified, COALESCE(indirect_object_identifier, '') "
            "FROM access WHERE service IN (%s) ORDER BY service, client;" % services)


def sqlite_argv(database_path: Path) -> List[str]:
    """sqlite3 command for one database; `-init /dev/null` stops it reading ~/.sqliterc."""
    return [SQLITE_BIN, "-init", "/dev/null", "-readonly", "-separator", FIELD_SEPARATOR, str(database_path), build_query()]


def parse_grant_rows(text: str) -> List[Dict[str, str]]:
    """Rows of sqlite3 output (separator FIELD_SEPARATOR) as dicts."""
    rows = []  # type: List[Dict[str, str]]
    for line in text.splitlines():
        fields = line.split(FIELD_SEPARATOR)
        if len(fields) != 5:
            continue
        service, client, auth_value, last_modified, target = fields
        rows.append({"service": SERVICE_NAMES.get(service, service), "client": client,
                     "auth": AUTH_VALUE_NAMES.get(auth_value, auth_value), "last_modified": last_modified,
                     "target": target})
    return rows


def collect(context: MachineContext) -> CollectorResult:
    """Grants from both databases; an unreadable database is an error and a failed source."""
    result = CollectorResult()
    databases = {
        "user": context.home / "Library" / "Application Support" / "com.apple.TCC" / "TCC.db",
        "system": SYSTEM_TCC_DATABASE,
    }
    for database_name, database_path in sorted(databases.items()):
        outcome = run_command(sqlite_argv(database_path), SQLITE_DEADLINE_SECONDS)
        if not outcome.succeeded:
            result.errors.append("%s TCC database unreadable (needs Full Disk Access): %s" % (
                database_name, describe_failure(outcome)))
            result.failed_sources.append(database_name)
            continue
        for row in parse_grant_rows(outcome.stdout):
            item_id = "tcc|%s|%s|%s|%s" % (database_name, row["service"], row["client"], row["target"])
            result.items.append(make_item(
                item_id, database_name, facts={"auth": row["auth"]}, info={"last_modified": row["last_modified"]},
                alert_high=row["service"] in HIGH_RISK_SERVICES and row["auth"] == "allowed"))
    return result
