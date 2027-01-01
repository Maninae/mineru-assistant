"""Recovery doctor: the five classes, and the evidence parsers behind them."""

import datetime as dt
import os
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from recovery_doctor import evidence as evidence_module  # noqa: E402
from recovery_doctor.classification import (  # noqa: E402
    DAEMON_CRASH, KERNEL_PANIC, NONE, PLANNED_RESTART, UNCLEAN_POWER, DaemonCrash, Evidence, classify, stopped_at,
)
from recovery_doctor.files import write_json_atomic  # noqa: E402

BOOT_TS = dt.datetime(2026, 3, 11, 1, 26).timestamp()
WTMP = """reboot time                                Wed Mar 11 2026 01:26
reboot time                                Sun Mar  1 2026 19:34
shutdown time                              Sun Mar  1 2026 19:34
reboot time                                Sat Feb 28 2026 13:59

wtmp begins Sat Feb 28 2026 13:00
"""


def new_boot(**changes):
    values = dict(boot_id="B", boot_ts=BOOT_TS, handled_boot_id="A", last_sign_ts=BOOT_TS - 180)
    values.update(changes)
    return Evidence(**values)


def crash(event_id="c1"):
    return DaemonCrash(event_id, BOOT_TS + 5000)


@pytest.mark.parametrize("evidence, expected", [
    (new_boot(clean_shutdown=True), PLANNED_RESTART),
    (new_boot(clean_shutdown=False), UNCLEAN_POWER),
    (new_boot(), UNCLEAN_POWER),
    (new_boot(clean_shutdown=False, panic_files=["x.panic"]), KERNEL_PANIC),
    (new_boot(handled_boot_id="B", daemon_crash=crash()), DAEMON_CRASH),
    (new_boot(handled_boot_id="B"), NONE),
    (new_boot(handled_boot_id="B", daemon_crash=crash(), handled_crash_id="c1"), NONE),
    (new_boot(first_run=True, handled_boot_id=""), NONE),
])
def test_every_class(evidence, expected):
    assert classify(evidence) == expected


def test_sigterm_marker_only_counts_without_a_wtmp_answer_and_near_the_boot():
    assert classify(new_boot(clean_marker_ts=BOOT_TS - 60)) == PLANNED_RESTART
    assert classify(new_boot(clean_marker_ts=BOOT_TS - 7200)) == UNCLEAN_POWER
    assert classify(new_boot(clean_marker_ts=BOOT_TS - 60, clean_shutdown=False)) == UNCLEAN_POWER


def test_work_stopped_at_the_last_sign_of_life_or_the_crash():
    assert stopped_at(new_boot(), UNCLEAN_POWER) == BOOT_TS - 180
    assert stopped_at(new_boot(last_sign_ts=None), UNCLEAN_POWER) == BOOT_TS
    assert stopped_at(new_boot(daemon_crash=crash()), DAEMON_CRASH) == BOOT_TS + 5000


def test_wtmp_tells_a_clean_restart_from_a_power_cut():
    records = evidence_module.parse_wtmp(WTMP)
    assert len(records) == 4
    assert evidence_module.previous_shutdown_was_clean(records, BOOT_TS) is False
    clean_boot = dt.datetime(2026, 3, 1, 19, 34, 30).timestamp()
    assert evidence_module.previous_shutdown_was_clean(records, clean_boot) is True
    assert evidence_module.previous_shutdown_was_clean(records, BOOT_TS + 86400) is None


def test_panic_files_must_postdate_the_last_sign_of_life(tmp_path):
    for name, when in (("old.panic", BOOT_TS - 9000), ("new.panic", BOOT_TS + 60), ("other.ips", BOOT_TS + 60),
                       ("much-later.panic", BOOT_TS + 90000)):
        (tmp_path / name).write_text("x")
        os.utime(tmp_path / name, (when, when))
    assert evidence_module.newest_panic_files(tmp_path, BOOT_TS - 180, BOOT_TS) == ["new.panic"]
    assert evidence_module.newest_panic_files(tmp_path / "missing", 0, BOOT_TS) == []


def test_watchdog_log_line_written_after_the_boot_is_not_a_sign_of_the_old_boot(tmp_path):
    log = tmp_path / "watchdog.log"
    log.write_text("[2026-03-11 01:18:00] INFO a\n[2026-03-11 01:23:46] INFO b\nno stamp\n[2026-03-11 01:31:00] INFO c\n")
    found = evidence_module.last_logged_ts_before(log, BOOT_TS)
    assert dt.datetime.fromtimestamp(found) == dt.datetime(2026, 3, 11, 1, 23, 46)


def test_previous_boot_survives_the_new_boots_first_beat(tmp_path):
    write_json_atomic(tmp_path / "heartbeat", {"boot_id": "A", "boot_ts": 10.0, "ts": 500.0})
    write_json_atomic(tmp_path / "clean-shutdown", {"boot_id": "A", "ts": 505.0})
    assert evidence_module.peek_previous_boot(tmp_path, "B")["last_beat_ts"] == 500.0
    assert not (tmp_path / "previous-boot.json").exists()  # peeking writes nothing
    assert evidence_module.preserve_previous_boot(tmp_path, "B")["last_beat_ts"] == 500.0
    write_json_atomic(tmp_path / "heartbeat", {"boot_id": "B", "boot_ts": 600.0, "ts": 610.0})
    record = evidence_module.preserve_previous_boot(tmp_path, "B")
    assert (record["last_beat_ts"], record["clean_marker_ts"], record["boot_ts"]) == (500.0, 505.0, 10.0)
    # Two boots later the old record no longer describes "the previous boot".
    assert evidence_module.preserve_previous_boot(tmp_path, "C")["last_beat_ts"] == 610.0


def test_crash_record_of_another_boot_is_ignored(tmp_path):
    write_json_atomic(tmp_path / "daemon-crash.json", {"boot_id": "A", "event_id": "e", "crashed_ts": 5})
    assert evidence_module.read_daemon_crash(tmp_path, "B") is None
    assert evidence_module.read_daemon_crash(tmp_path, "A").event_id == "e"


@pytest.mark.parametrize("clean, shutdown_ts, marker_ts, stopped", [
    (False, None, BOOT_TS - 7200, True),              # unloaded by hand, then a power cut
    (False, None, None, False),                       # an ordinary power cut
    (True, BOOT_TS - 36000, BOOT_TS - 36060, False),  # shut down for the night
    (True, BOOT_TS - 60, BOOT_TS - 7200, True),       # unloaded by hand, restarted later
    (None, None, BOOT_TS - 7200, False),
])
def test_a_heartbeat_stopped_by_hand_is_told_apart_from_a_shutdown(clean, shutdown_ts, marker_ts, stopped):
    evidence = new_boot(clean_shutdown=clean, clean_marker_ts=marker_ts)
    evidence_module.judge_heartbeat_stop(evidence, shutdown_ts)
    assert evidence.heartbeat_stopped is stopped
