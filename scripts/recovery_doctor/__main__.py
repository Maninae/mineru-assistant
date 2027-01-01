"""Command line of the recovery doctor.

Python 3.9 compatible.
  python3 -m recovery_doctor                     one recovery check (launchd: at login; heartbeat: after a daemon crash)
  python3 -m recovery_doctor heartbeat           the KeepAlive sibling
  python3 -m recovery_doctor wip-snapshot        snapshot refs for every dirty worktree
  python3 -m recovery_doctor app-state --app NAME --set key=value

RECOVERY_DRY_RUN=1 (or --dry-run) prints the plan and changes nothing. The fake-evidence flags
(--boot-time, --last-heartbeat, --now, --clean, --panic, --daemon-crash) force a dry run.
"""

import argparse
import datetime as dt
import logging
import logging.handlers
import os
import sys
import traceback
from typing import List, Optional

from health_watchdog.missed_runs import pause_status
from recovery_doctor import delivery
from recovery_doctor.app_state import set_state_value
from recovery_doctor.classification import NONE, DaemonCrash, Evidence
from recovery_doctor.files import exclusive_lock
from recovery_doctor.heartbeat import run_heartbeat
from recovery_doctor.recovery import RunOptions, recover, skip_while_paused
from recovery_doctor.settings import DOCTOR_JOB_NAME, HEARTBEAT_JOB_NAME, Settings, load_settings
from recovery_doctor.wip_snapshot import CLEAN, snapshot_all

logger = logging.getLogger("recovery_doctor")

LOG_ROTATE_BYTES = 1_000_000
LOG_ROTATE_COUNT = 3
FAKE_TIME_FORMAT = "%Y-%m-%d %H:%M"


def setup_logging(settings: Settings, name: str, dry_run: bool) -> None:
    """Rotating file log; a dry run logs to stderr only and creates nothing."""
    logger.setLevel(logging.INFO)
    if dry_run:
        handler = logging.StreamHandler(sys.stderr)  # type: logging.Handler
    else:
        settings.log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            str(settings.log_dir / (name + ".log")), maxBytes=LOG_ROTATE_BYTES, backupCount=LOG_ROTATE_COUNT)
    handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logger.addHandler(handler)


def local_time(text: str) -> dt.datetime:
    """argparse type: local `YYYY-MM-DD HH:MM`."""
    try:
        return dt.datetime.strptime(text, FAKE_TIME_FORMAT)
    except ValueError:
        raise argparse.ArgumentTypeError("expected 'YYYY-MM-DD HH:MM'")


def build_parser() -> argparse.ArgumentParser:
    """Subcommands and the fake-evidence flags."""
    parser = argparse.ArgumentParser(prog="recovery_doctor")
    parser.add_argument("command", nargs="?", default="run", choices=["run", "heartbeat", "wip-snapshot", "app-state"])
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--boot-time", type=local_time)
    parser.add_argument("--last-heartbeat", type=local_time)
    parser.add_argument("--now", type=local_time)
    parser.add_argument("--clean", action="store_true", help="fake: the previous boot shut down cleanly")
    parser.add_argument("--panic", action="store_true", help="fake: a panic report exists")
    parser.add_argument("--daemon-crash", type=local_time, help="fake: the chat daemon crashed at this time")
    parser.add_argument("--skip-git-check", action="store_true")
    parser.add_argument("--app")
    parser.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    return parser


def fake_evidence(arguments: argparse.Namespace) -> Optional[Evidence]:
    """Evidence from the flags, or None when none were given."""
    if arguments.daemon_crash is not None:
        crash_ts = arguments.daemon_crash.timestamp()
        return Evidence(boot_id="fake", boot_ts=crash_ts - 86400, handled_boot_id="fake",
                        daemon_crash=DaemonCrash("fake-crash", crash_ts))
    if arguments.boot_time is None:
        return None
    heartbeat = arguments.last_heartbeat or arguments.boot_time - dt.timedelta(minutes=5)
    return Evidence(boot_id="fake", boot_ts=arguments.boot_time.timestamp(), handled_boot_id="earlier",
                    last_sign_ts=heartbeat.timestamp(), last_sign_source="given on the command line",
                    clean_shutdown=arguments.clean, panic_files=["fake.panic"] if arguments.panic else [])


def command_run(settings: Settings, arguments: argparse.Namespace, dry_run: bool) -> int:
    """One doctor run under the single-instance lock."""
    options = RunOptions(dry_run=dry_run, now=arguments.now, evidence=fake_evidence(arguments),
                         skip_git_check=arguments.skip_git_check)
    if dry_run:
        print("class: %s" % recover(settings, options))
        return 0
    with exclusive_lock(settings.recovery_dir / "doctor.lock", blocking=False) as acquired:
        if not acquired:
            logger.info("another doctor is running; exiting")
            return 0
        if recover(settings, options) != NONE:
            # A recovery can last hours, and a kickstart during it does nothing: look for a new crash once more.
            recover(settings, options)
    return 0


def command_app_state(settings: Settings, arguments: argparse.Namespace) -> int:
    """Write keys into an app's state file."""
    spec = next((app for app in settings.apps if app.name == arguments.app), None)
    if spec is None or spec.state_file is None:
        print("no app named %r with a state_file in the config" % arguments.app, file=sys.stderr)
        return 2
    for assignment in arguments.set:
        key, separator, value = assignment.partition("=")
        if not key or not separator:
            print("--set needs KEY=VALUE", file=sys.stderr)
            return 2
        set_state_value(spec.state_file, key, value)
    return 0


def report_crash(settings: Settings, command: str) -> None:
    """Log the traceback; a crashed doctor run also says so on Telegram (class of the error only)."""
    logger.error("%s crashed:\n%s", command, traceback.format_exc())
    if command == "run":
        kind = type(sys.exc_info()[1]).__name__
        delivery.send_telegram_line(settings, "Recovery doctor crashed (%s). See logs/%s/." % (kind, DOCTOR_JOB_NAME))


def main(argv: Optional[List[str]] = None) -> int:
    """Parse, pause check, dispatch."""
    arguments = build_parser().parse_args(argv)
    settings = load_settings()
    faked = any(value is not None for value in (
        arguments.boot_time, arguments.last_heartbeat, arguments.now, arguments.daemon_crash))
    requested = os.environ.get("RECOVERY_DRY_RUN", "").strip().lower() not in ("", "0", "false", "no")
    dry_run = arguments.dry_run or requested or faked or arguments.clean or arguments.panic
    job_name = HEARTBEAT_JOB_NAME if arguments.command in ("heartbeat", "wip-snapshot") else DOCTOR_JOB_NAME
    setup_logging(settings, job_name, dry_run)
    for error in settings.config_errors:
        logger.warning("config: %s", error)
    if arguments.command == "app-state":
        return command_app_state(settings, arguments)
    paused, _ = pause_status(job_name, settings.home / "cache" / "paused-jobs", dt.date.today())
    if paused and not dry_run and arguments.command != "heartbeat":
        logger.info("%s is paused; nothing done", job_name)
        if arguments.command == "run":
            skip_while_paused(settings)
        return 0
    try:
        if arguments.command == "heartbeat":
            return run_heartbeat(settings)
        if arguments.command == "wip-snapshot":
            for result in snapshot_all(settings, dry_run):
                if dry_run and result.note != CLEAN:
                    print("%s: %s" % (result.worktree, result.note))
            return 0
        return command_run(settings, arguments, dry_run)
    except Exception:  # noqa: BLE001 - the doctor must leave a trace of its own failure
        if dry_run:
            raise
        report_crash(settings, arguments.command)
        return 1


if __name__ == "__main__":
    sys.exit(main())
