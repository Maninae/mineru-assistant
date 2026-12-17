"""Run one unit of scan work in a daemon thread under a wall-clock deadline.

Python 3.9 compatible (see config.py).

A collector can hang in-process (an open() on a privacy-protected file blocks in
the kernel) or raise. Either way the scan must go on:
  - the work runs in a daemon thread; join(deadline) returns even if it is stuck;
  - a stuck thread is abandoned (the CLI exits with os._exit, so it cannot block exit);
  - an exception becomes an error string with the exception type, never a traceback dump.
"""

import logging
import threading
import time
from typing import Any, Callable, Optional, Tuple

from security_scan.model import CollectorResult
from security_scan.untrusted_text import clean_untrusted

logger = logging.getLogger("security_scan")


def run_with_thread_deadline(work: Callable[[], Any], deadline_seconds: float) -> Tuple[Optional[Any], str, float]:
    """Call work() in a daemon thread.

    Args:
        work: zero-argument callable.
        deadline_seconds: how long to wait before abandoning it.
    Returns:
        (value, error, seconds): value is None and error non-empty on timeout or exception.
    """
    outcome = {}  # type: dict
    started = time.monotonic()

    def target() -> None:
        try:
            outcome["value"] = work()
        except Exception as work_error:  # noqa: BLE001 (isolation boundary: any failure is reported, not raised)
            outcome["error"] = "%s: %s" % (type(work_error).__name__, work_error)

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(deadline_seconds)
    elapsed = time.monotonic() - started
    if worker.is_alive():
        return None, "did not finish within %gs (abandoned)" % deadline_seconds, elapsed
    if "error" in outcome:
        return None, outcome["error"], elapsed
    return outcome.get("value"), "", elapsed


class ScanBudget:
    """Wall-clock budget shared by every step of one scan (reserve kept for writing the report)."""

    def __init__(self, total_seconds: float, reserve_seconds: float) -> None:
        self.ends_at = time.monotonic() + total_seconds - reserve_seconds

    def allowance(self, requested_seconds: float) -> float:
        """The step's deadline cut to what is left (0 when the budget is spent)."""
        return max(0.0, min(requested_seconds, self.ends_at - time.monotonic()))


SKIPPED_FOR_BUDGET = "skipped: scan time budget exhausted"


def run_collector(name: str, collect: Callable[[], CollectorResult], deadline_seconds: float,
                  budget: Optional[ScanBudget] = None) -> CollectorResult:
    """Run one collector; a hang, crash, or exhausted budget yields an incomplete result carrying the error."""
    if budget is not None:
        deadline_seconds = budget.allowance(deadline_seconds)
        if deadline_seconds <= 0:
            logger.warning("collector %s %s", name, SKIPPED_FOR_BUDGET)
            return CollectorResult(complete=False, errors=[SKIPPED_FOR_BUDGET])
    value, error, elapsed = run_with_thread_deadline(collect, deadline_seconds)
    if error or not isinstance(value, CollectorResult):
        reason = error or "returned %s instead of a CollectorResult" % type(value).__name__
        logger.warning("collector %s failed: %s", name, clean_untrusted(reason))
        result = CollectorResult(complete=False, errors=["collector failed: %s" % reason])
    else:
        result = value
    result.seconds = round(elapsed, 2)
    logger.info("collector %s: %d items, %d errors, %.1fs", name, len(result.items), len(result.errors), elapsed)
    return result
