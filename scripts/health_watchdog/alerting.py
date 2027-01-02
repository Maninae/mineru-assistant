"""Alert formatting and delivery: one message per run, with a bounded fallback.

Python 3.9 compatible (see config.py).

Delivery reuses the workspace's established path, `scripts/deliver-output.py --raw`
(every surface that is on, also mirrored into the assistant's inject queue). It runs as
a bounded subprocess and succeeds when one surface took the message. When it fails, or only the web
chat took it (its push needs the web app to be up), a macOS notification is attempted as well,
under a deadline, because osascript itself can hang while tccd is stuck. The message is in the
local log either way.
"""

import datetime as dt
import socket
from typing import List

from health_watchdog.config import DELIVER_DEADLINE_SECONDS, DELIVER_SCRIPT, NOTIFY_DEADLINE_SECONDS
from health_watchdog.findings import SEVERITY_ICON, Finding
from health_watchdog.subprocess_deadline import CommandOutcome, run_with_deadline

PYTHON_BIN = "/usr/bin/python3"
OUTBOUND_SOURCE = "health-watchdog"
OSASCRIPT_BIN = "/usr/bin/osascript"
HEADER_ICON = "🩺"
RECOVERED_ICON = "✅"
DETAIL_PREFIX = "   · "
NOTIFICATION_MAX_CHARS = 200
# deliver-output.py prints this after exit 0, followed by the surfaces that should have rung the phone.
PHONE_NOT_PINGED_PREFIX = "Phone not pinged: "
RECOVERED_TITLES = {
    "tcc": "tccd responsiveness",
    "tccd_cpu": "tccd CPU",
    "memory": "memory pressure",
    "load": "load average",
    "disk": "disk space",
    "landline": "Landline silent kills",
    "hung_jobs_survivor": "unkillable hung-job processes (gone now)",
    "orbstack": "OrbStack responsiveness",
    "orbstack_stuck_exit": "OrbStack helper stuck in exit (gone now)",
    "browser_open": "stealth browser opens pages again",
}
# Per-job checks ("missed_run:<label>") recover with the label named.
RECOVERED_PREFIX_TITLES = {
    "missed_run:": "%s ran again",
}
CRASH_NOTE_MAX_CHARS = 300


def recovered_title(check_id: str) -> str:
    """Human name of a recovered check; prefixed per-job ids name the job."""
    if check_id in RECOVERED_TITLES:
        return RECOVERED_TITLES[check_id]
    for prefix, template in RECOVERED_PREFIX_TITLES.items():
        if check_id.startswith(prefix):
            return template % check_id[len(prefix):]
    return check_id


def short_hostname() -> str:
    """Hostname without the domain suffix."""
    return socket.gethostname().split(".", 1)[0]


def format_alert_message(to_send: List[Finding], recovered: List[str], now: dt.datetime) -> str:
    """Compose the single per-run message: header, one block per finding, recoveries."""
    lines = ["%s health-watchdog on %s, %s" % (HEADER_ICON, short_hostname(), now.strftime("%H:%M"))]
    for finding in to_send:
        lines.append("%s %s %s" % (SEVERITY_ICON[finding.severity], finding.severity.value, finding.title))
        for detail in finding.details:
            lines.append(DETAIL_PREFIX + detail)
    for check_id in recovered:
        lines.append("%s recovered: %s" % (RECOVERED_ICON, recovered_title(check_id)))
    return "\n".join(lines)


def format_crash_message(error_text: str, now: dt.datetime) -> str:
    """Short note sent when the watchdog itself crashed (details are in its log)."""
    last_line = error_text.strip().splitlines()[-1] if error_text.strip() else "unknown error"
    return "%s health-watchdog on %s CRASHED at %s: %s. See logs/health-watchdog/watchdog.log." % (
        HEADER_ICON, short_hostname(), now.strftime("%H:%M"), last_line[:CRASH_NOTE_MAX_CHARS])


def send_alert(message: str) -> CommandOutcome:
    """Deliver via deliver-output.py --raw under a deadline."""
    return run_with_deadline([PYTHON_BIN, str(DELIVER_SCRIPT), "--source", OUTBOUND_SOURCE, "--raw", message],
                             DELIVER_DEADLINE_SECONDS)


def phone_was_pinged(outcome: CommandOutcome) -> bool:
    """False when the alert arrived somewhere but the surface that rings the phone failed."""
    return not any(line.startswith(PHONE_NOT_PINGED_PREFIX) for line in outcome.stdout.splitlines())


def notify_macos(message: str) -> CommandOutcome:
    """Best-effort local notification, bounded so a stuck osascript cannot hang us."""
    body = message.replace('"', "'")[:NOTIFICATION_MAX_CHARS]
    script = 'display notification "%s" with title "health-watchdog"' % body
    return run_with_deadline([OSASCRIPT_BIN, "-e", script], NOTIFY_DEADLINE_SECONDS)
