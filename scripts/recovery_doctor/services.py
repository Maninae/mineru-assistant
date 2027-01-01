"""Probe the KeepAlive services and start, once per boot, the ones that are down.

Python 3.9 compatible. `launchctl kickstart` only: never `brew services` (it rewrites the plist
and drops hand-added settings), never a bootstrap of a label launchd does not know.

- down (loaded, no pid): one kickstart.
- running but its URL does not answer: reported; restarted (`kickstart -k`) only when the
  service's config says `restart_if_unresponsive`.
- Services get SERVICE_PROBE_ATTEMPTS looks first, because launchd is starting them right now too.
- `claim(label)` is asked before every kickstart and persists the attempt first, so nothing can
  turn this into a restart loop.
"""

import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from health_watchdog.subprocess_deadline import CommandOutcome
from recovery_doctor.launchd_table import LaunchdRow, kickstart, read_launchctl_table
from recovery_doctor.settings import (
    HTTP_PROBE_TIMEOUT_SECONDS, SERVICE_PROBE_ATTEMPTS, SERVICE_PROBE_INTERVAL_SECONDS, ServiceSpec,
)

UP = "up"
NOT_LOADED = "not loaded in launchd"
NOT_RUNNING = "not running"
NOT_ANSWERING = "running but not answering"
UNKNOWN = "unknown (launchctl failed)"

LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@dataclass
class ServiceResult:
    """One service after recovery."""

    spec: ServiceSpec
    state: str
    action: str = ""

    @property
    def healthy(self) -> bool:
        """True when it runs and, if it has a URL, answers."""
        return self.state == UP


def url_answers(url: str) -> bool:
    """Any HTTP response counts, error statuses included; the probe is loopback only."""
    try:
        with LOCAL_OPENER.open(url, timeout=HTTP_PROBE_TIMEOUT_SECONDS):
            return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError, urllib.error.URLError):
        return False


def service_state(spec: ServiceSpec, table: Optional[Dict[str, LaunchdRow]], answers: Callable[[str], bool]) -> str:
    """Classify one service from a launchctl table and its URL."""
    if table is None:
        return UNKNOWN
    row = table.get(spec.label)
    if row is None:
        return NOT_LOADED
    if row.pid is None:
        return NOT_RUNNING
    return UP if not spec.url or answers(spec.url) else NOT_ANSWERING


class ServiceRecovery:
    """Probe, kickstart, re-probe; collaborators are injectable for tests."""

    def __init__(
        self, claim: Callable[[str], bool], dry_run: bool,
        read_table: Callable[[], Optional[Dict[str, LaunchdRow]]] = read_launchctl_table,
        answers: Callable[[str], bool] = url_answers,
        start: Callable[[str, bool], CommandOutcome] = kickstart,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.claim = claim
        self.dry_run = dry_run
        self.read_table = read_table
        self.answers = answers
        self.start = start
        self.sleep = sleep

    def settle(self, specs: List[ServiceSpec]) -> Dict[str, str]:
        """label -> state after up to SERVICE_PROBE_ATTEMPTS looks (one look in a dry run)."""
        states = {}  # type: Dict[str, str]
        attempts = 1 if self.dry_run else SERVICE_PROBE_ATTEMPTS
        for attempt in range(attempts):
            table = self.read_table()
            for spec in specs:
                if states.get(spec.label) != UP:
                    states[spec.label] = service_state(spec, table, self.answers)
            if all(state in (UP, NOT_LOADED) for state in states.values()) or attempt == attempts - 1:
                break
            self.sleep(SERVICE_PROBE_INTERVAL_SECONDS)
        return states

    def recover(self, specs: List[ServiceSpec]) -> List[ServiceResult]:
        """One result per configured service."""
        states = self.settle(specs)
        results = [ServiceResult(spec, states[spec.label]) for spec in specs]
        restarted = []  # type: List[ServiceResult]
        for result in results:
            kill_first = result.state == NOT_ANSWERING
            if result.state != NOT_RUNNING and not (kill_first and result.spec.restart_if_unresponsive):
                continue
            if self.dry_run:
                result.action = "would restart once" if kill_first else "would kickstart once"
            elif not self.claim(result.spec.label):
                result.action = "already kickstarted once this boot; left alone"
            else:
                outcome = self.start(result.spec.label, kill_first)
                result.action = "kickstarted" if outcome.succeeded else "kickstart failed"
                restarted.append(result)
        if restarted:
            after = self.settle([result.spec for result in restarted])
            for result in restarted:
                result.state = after[result.spec.label]
        return results


def unanswered_serve_ports(targets: Dict[str, str], answers: Callable[[str], bool] = url_answers) -> List[str]:
    """Served addresses whose local origin does not answer (host part dropped: ports are enough)."""
    return sorted("%s -> %s" % (address.rsplit(":", 1)[-1], origin)
                  for address, origin in targets.items() if not answers(origin))
