"""What happened: one of five classes from plain evidence. Pure, no commands, no clock.

Python 3.9 compatible.

| Class | When |
|---|---|
| none | nothing since the last handled boot or daemon crash (or the very first run) |
| planned_restart | new boot, and the previous one ended with a clean shutdown |
| kernel_panic | new boot and a panic report appeared after the last sign of life |
| unclean_power | new boot, no clean shutdown, no panic report (power cut or forced power-off) |
| daemon_crash | same boot, and the heartbeat recorded an abnormal exit of the chat daemon |

The class picks the wording and skips what cannot apply (a daemon crash misses no scheduled job).
"""

from dataclasses import dataclass, field
from typing import List, Optional

NONE = "none"
PLANNED_RESTART = "planned_restart"
UNCLEAN_POWER = "unclean_power"
KERNEL_PANIC = "kernel_panic"
DAEMON_CRASH = "daemon_crash"
REBOOT_CLASSES = (PLANNED_RESTART, UNCLEAN_POWER, KERNEL_PANIC)
# A marker written this close to the boot is a shutdown, not a restart of the heartbeat job.
MARKER_TO_BOOT_MAX_SECONDS = 600


@dataclass
class DaemonCrash:
    """One abnormal daemon exit, as recorded by the heartbeat process."""

    event_id: str
    crashed_ts: float
    life_started_ts: Optional[float] = None


@dataclass
class Evidence:
    """Everything the classification reads.

    - last_sign_ts: newest proof the previous boot was alive.
    - clean_shutdown: wtmp's answer (None when it cannot tell).
    - unloaded_before: scheduled jobs that were unloaded by hand when the previous boot ended.
    - heartbeat_stopped: someone unloaded the heartbeat itself well before the machine went down.
    - clean_marker_ts: when the heartbeat process caught SIGTERM, if it was the last thing it did.
    """

    boot_id: str
    boot_ts: float
    first_run: bool = False
    handled_boot_id: str = ""
    handled_crash_id: str = ""
    last_sign_ts: Optional[float] = None
    last_sign_source: str = ""
    previous_boot_ts: Optional[float] = None
    clean_shutdown: Optional[bool] = None
    clean_marker_ts: Optional[float] = None
    panic_files: List[str] = field(default_factory=list)
    daemon_crash: Optional[DaemonCrash] = None
    unloaded_before: List[str] = field(default_factory=list)
    heartbeat_stopped: bool = False


def shut_down_cleanly(evidence: Evidence) -> bool:
    """wtmp decides; the SIGTERM marker only when wtmp has no record of this boot."""
    if evidence.clean_shutdown is not None:
        return evidence.clean_shutdown
    if evidence.clean_marker_ts is None:
        return False
    return 0 <= evidence.boot_ts - evidence.clean_marker_ts <= MARKER_TO_BOOT_MAX_SECONDS


def classify(evidence: Evidence) -> str:
    """Exactly one class; see the module table."""
    if evidence.first_run:
        return NONE
    if evidence.boot_id != evidence.handled_boot_id:
        if evidence.panic_files:
            return KERNEL_PANIC
        return PLANNED_RESTART if shut_down_cleanly(evidence) else UNCLEAN_POWER
    if evidence.daemon_crash is not None and evidence.daemon_crash.event_id != evidence.handled_crash_id:
        return DAEMON_CRASH
    return NONE


def stopped_at(evidence: Evidence, incident: str) -> float:
    """When the work stopped: the crash for a daemon crash, else the last sign of life (or the boot)."""
    if incident == DAEMON_CRASH and evidence.daemon_crash is not None:
        return evidence.daemon_crash.crashed_ts
    return evidence.last_sign_ts if evidence.last_sign_ts is not None else evidence.boot_ts


def killed_before(evidence: Evidence, incident: str) -> float:
    """Anything still writing at or after this moment survived: daemon respawn, or this boot."""
    if incident == DAEMON_CRASH and evidence.daemon_crash is not None:
        return evidence.daemon_crash.crashed_ts
    return evidence.boot_ts


def life_started_at(evidence: Evidence, incident: str) -> Optional[float]:
    """Start of the life that just ended; work that stopped before it belongs to an older incident."""
    if incident == DAEMON_CRASH and evidence.daemon_crash is not None:
        return evidence.daemon_crash.life_started_ts
    return evidence.previous_boot_ts
