"""Recovery doctor: which missed jobs run late (windows, exclusions) and how they are run."""

import datetime as dt
import json
import os
import plistlib
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from health_watchdog.subprocess_deadline import CommandOutcome  # noqa: E402
from recovery_doctor import catch_up  # noqa: E402
from recovery_doctor.catch_up_runner import (  # noqa: E402
    CatchUpRunner, collect_missed_jobs, load_scheduled_plists, plan_catch_up,
)
from recovery_doctor.launchd_table import LaunchdRow  # noqa: E402
from recovery_doctor.settings import load_settings  # noqa: E402

PREFIX = "com.example"
STOPPED = dt.datetime(2026, 3, 10, 23, 50)  # a Tuesday night
MORNING = dt.datetime(2026, 3, 11, 8, 0)
ALLOWLIST = [
    {"label": "consolidation", "pass_missed_date": True},
    {"label": "brief", "before": "10:00"},
    {"label": "weekly", "within_hours": 24},
    {"label": "scan"},
]


def at(hour, minute=0, **extra):
    return dict({"Hour": hour, "Minute": minute}, **extra)


SCHEDULES = {"consolidation": at(1), "brief": at(7), "weekly": at(2, 27, Weekday=3), "scan": at(5, 15),
             "news": at(6), "hourly": None}


class Workspace:
    """A throwaway MINERU_HOME + HOME with plists, scripts, and a config."""

    def __init__(self, root, config=None, scripts=None):
        self.home = root / "ws"
        self.agents = root / "user" / "Library" / "LaunchAgents"
        for folder in (self.home / "config", self.home / "scripts", self.home / "recurring", self.agents):
            folder.mkdir(parents=True)
        (self.home / "config" / "recovery-doctor.json").write_text(json.dumps(config or {"catch_up": ALLOWLIST}))
        for name, calendar in SCHEDULES.items():
            script = self.home / "scripts" / (name + ".sh")
            script.write_text((scripts or {}).get(name, "echo hi\n"))
            plist = {"Label": "%s.%s" % (PREFIX, name), "ProgramArguments": ["/bin/bash", str(script)],
                     "EnvironmentVariables": {"JOB": name}, "WorkingDirectory": str(self.home)}
            plist.update({"StartCalendarInterval": calendar} if calendar else {"StartInterval": 3600})
            with open(self.agents / (plist["Label"] + ".plist"), "wb") as handle:
                plistlib.dump(plist, handle)
        self.settings = load_settings({"HOME": str(root / "user"), "MINERU_HOME": str(self.home),
                                       "MINERU_LAUNCHD_PREFIX": PREFIX})
        self.table = {"%s.%s" % (PREFIX, name): LaunchdRow(None, 0) for name in SCHEDULES}

    def log(self, job, name, text, when):
        path = self.home / "logs" / job / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.utime(path, (when.timestamp(), when.timestamp()))

    def plan(self, now, stopped=STOPPED):
        jobs = collect_missed_jobs(self.settings, load_scheduled_plists(self.settings), self.table, stopped, now)
        return {d.label.rsplit(".", 1)[-1]: d for d in plan_catch_up(self.settings, jobs, now)}


def test_morning_after_runs_the_allowlist_in_order_and_reports_the_rest(tmp_path):
    workspace = Workspace(tmp_path)
    decisions = workspace.plan(MORNING)
    assert list(decisions) == ["consolidation", "brief", "weekly", "scan", "news"]
    assert [d.action for d in decisions.values()] == [catch_up.RUN] * 4 + [catch_up.REPORT_ONLY]
    assert decisions["consolidation"].run_dates == ["2026-03-10"]  # the day before its slot
    assert "hourly" not in decisions  # interval jobs fire again by themselves


@pytest.mark.parametrize("now, action", [
    (dt.datetime(2026, 3, 11, 9, 59), catch_up.RUN),
    (dt.datetime(2026, 3, 11, 10, 0), catch_up.SKIP),
    (dt.datetime(2026, 3, 11, 14, 0), catch_up.SKIP),
])
def test_morning_brief_window_closes_at_ten(tmp_path, now, action):
    assert Workspace(tmp_path).plan(now)["brief"].action == action


def test_weekly_job_expires_after_24_hours(tmp_path):
    workspace = Workspace(tmp_path)
    assert workspace.plan(dt.datetime(2026, 3, 12, 2, 0))["weekly"].action == catch_up.RUN
    assert workspace.plan(dt.datetime(2026, 3, 12, 3, 0))["weekly"].action == catch_up.SKIP


def test_several_missed_nights_become_one_dated_run_each_oldest_first_capped(tmp_path):
    decision = Workspace(tmp_path).plan(dt.datetime(2026, 3, 15, 8, 0))["consolidation"]
    assert decision.run_dates == ["2026-03-12", "2026-03-13", "2026-03-14"]
    assert "newest 3 of 5" in decision.reason


def test_a_job_that_ran_since_its_slot_is_not_missed(tmp_path):
    workspace = Workspace(tmp_path)
    workspace.log("scan", "x.log", "done", dt.datetime(2026, 3, 11, 5, 20))
    assert "scan" not in workspace.plan(MORNING)


def test_paused_running_unloaded_and_due_again_jobs_do_not_run(tmp_path):
    workspace = Workspace(tmp_path)
    paused = workspace.home / "cache" / "paused-jobs"
    paused.mkdir(parents=True)
    (paused / "brief.until").write_text("2026-03-20")
    workspace.table[PREFIX + ".weekly"] = LaunchdRow(4242, 0)
    del workspace.table[PREFIX + ".consolidation"]
    decisions = workspace.plan(MORNING)
    assert decisions["brief"].reason == "paused"
    assert decisions["weekly"].reason == "already running"
    assert "consolidation" not in decisions
    assert workspace.plan(dt.datetime(2026, 3, 12, 5, 0))["scan"].reason == "due again at 05:15"


def test_job_cut_off_mid_run_is_caught_up_and_a_finished_one_is_not(tmp_path):
    workspace = Workspace(tmp_path)
    stopped = dt.datetime(2026, 3, 11, 5, 25)
    now = dt.datetime(2026, 3, 11, 5, 40)
    workspace.log("scan", "2026-03-11_05-15-02.log", "Starting\n", dt.datetime(2026, 3, 11, 5, 24))
    assert workspace.plan(now, stopped)["scan"].reason == "was cut off mid-run"
    workspace.log("scan", "2026-03-11_05-15-02.log", "Starting\nDone (final rc=0)\n", dt.datetime(2026, 3, 11, 5, 24))
    assert "scan" not in workspace.plan(now, stopped)


# --- sends, spends, deletes -----------------------------------------------------------

@pytest.mark.parametrize("script", [
    "python3 deliver-output.py brief.md --imessage-keychain someone\n",
    "imsg send --to x --text y\n",
    "gog-firewall gmail send --to x\n",
    "tool apply --delete-mode unlink\n",
])
def test_allowlisted_job_whose_script_sends_or_deletes_is_refused(tmp_path, script):
    decision = Workspace(tmp_path, scripts={"scan": script}).plan(MORNING)["scan"]
    assert decision.action == catch_up.REPORT_ONLY and "refused" in decision.reason


def test_the_instruction_file_is_checked_too(tmp_path):
    workspace = Workspace(tmp_path, scripts={"scan": "run recurring/scan.md\n"})
    (workspace.home / "recurring" / "scan.md").write_text("then `imsg send` it to them")
    assert workspace.plan(MORNING)["scan"].action == catch_up.REPORT_ONLY


def test_unreadable_script_is_refused(tmp_path):
    workspace = Workspace(tmp_path)
    os.replace(workspace.home / "scripts" / "scan.sh", workspace.home / "scripts" / "gone.sh")
    assert workspace.plan(MORNING)["scan"].action == catch_up.REPORT_ONLY


def test_config_cannot_allow_a_never_job_nor_widen_a_window_by_typo(tmp_path):
    settings = Workspace(tmp_path, {"catch_up": [
        {"label": "financial-checkup"}, {"label": "cleanup-retention"}, {"label": "brief", "befor": "10:00"},
        {"label": "brief", "before": "25:00"}, {"label": "weekly", "within_hours": "x"}, {"label": "scan"}]}).settings
    assert [rule.label for rule in settings.catch_up] == [PREFIX + ".scan"]
    assert len(settings.config_errors) == 5


# --- running ----------------------------------------------------------------------------

class FakeLaunchd:
    """Kickstart + launchctl table with a fake clock; each job takes 60 s."""

    def __init__(self, status=0, never_ends=False):
        self.clock, self.started, self.children, self.status, self.never_ends = 0.0, [], [], status, never_ends
        self.unloaded = set()

    def start(self, label):
        self.started.append((label, self.clock))
        return CommandOutcome([], "ok", 0)

    def table(self):
        rows = {"%s.%s" % (PREFIX, name): LaunchdRow(None, 0) for name in SCHEDULES if name not in self.unloaded}
        if not self.started:
            return rows
        label, since = self.started[-1]
        busy = self.never_ends or self.clock - since < 60
        rows[label] = LaunchdRow(77 if busy else None, self.status)
        return rows

    def sleep(self, seconds):
        self.clock += seconds

    def run(self, argv, deadline, env=None, cwd=None):
        self.children.append((argv, env["JOB"], cwd))
        self.child_env = env
        self.clock += 60
        return CommandOutcome(argv, "ok", 0)


def runner_for(workspace, launchd, now=lambda: MORNING):
    return CatchUpRunner(workspace.settings, load_scheduled_plists(workspace.settings), start=launchd.start,
                         read_table=launchd.table, run=launchd.run, sleep=launchd.sleep,
                         monotonic=lambda: launchd.clock, now=now)


def test_dated_job_runs_as_a_child_with_its_plist_environment_and_others_are_kickstarted(tmp_path):
    workspace, launchd = Workspace(tmp_path), FakeLaunchd()
    results = runner_for(workspace, launchd).run_all(list(workspace.plan(MORNING).values()))
    argv, job, cwd = launchd.children[0]
    assert argv[-1] == "2026-03-10" and argv[0] == "/bin/bash" and job == "consolidation" and cwd == str(workspace.home)
    assert [label for label, _ in launchd.started] == [PREFIX + "." + n for n in ("brief", "weekly", "scan")]
    assert all(result.ok for result in results) and len(results) == 4


def test_window_is_checked_again_right_before_the_start(tmp_path):
    workspace, launchd = Workspace(tmp_path), FakeLaunchd()
    decisions = list(workspace.plan(MORNING).values())
    results = runner_for(workspace, launchd, now=lambda: dt.datetime(2026, 3, 11, 10, 5)).run_all(decisions)
    assert PREFIX + ".brief" not in [label for label, _ in launchd.started]
    assert [r.detail for r in results if r.name == "brief"][0].startswith("not run")


def test_a_pause_or_an_own_scheduled_run_during_the_catch_up_is_respected(tmp_path):
    workspace, launchd = Workspace(tmp_path), FakeLaunchd()
    decisions = list(workspace.plan(MORNING).values())
    launchd.unloaded = {"consolidation", "weekly"}  # "pause everything" while the doctor is still working
    paused = workspace.home / "cache" / "paused-jobs"
    paused.mkdir(parents=True)
    (paused / "brief.until").write_text("2026-03-20")
    late = dt.datetime(2026, 3, 11, 5, 0)
    results = {r.name.split()[0]: r.detail for r in runner_for(workspace, launchd, now=lambda: late).run_all(decisions)}
    assert launchd.started == [] and launchd.children == []
    assert "unloaded" in results["consolidation"] and "unloaded" in results["weekly"]
    assert "paused" in results["brief"] and "due again" in results["scan"]


def test_children_do_not_inherit_the_doctors_python_path(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/somewhere/scripts")
    workspace, launchd = Workspace(tmp_path), FakeLaunchd()
    runner_for(workspace, launchd).run_all(list(workspace.plan(MORNING).values()))
    assert "PYTHONPATH" not in launchd.child_env


def test_jobs_unloaded_before_the_outage_are_not_caught_up(tmp_path):
    workspace = Workspace(tmp_path)
    jobs = collect_missed_jobs(workspace.settings, load_scheduled_plists(workspace.settings), workspace.table,
                               STOPPED, MORNING, frozenset([PREFIX + ".scan"]))
    decisions = {d.label: d.action for d in plan_catch_up(workspace.settings, jobs, MORNING)}
    assert decisions[PREFIX + ".scan"] == catch_up.SKIP and decisions[PREFIX + ".brief"] == catch_up.RUN


def test_failures_and_the_total_budget_are_reported(tmp_path):
    workspace = Workspace(tmp_path)
    failing = runner_for(workspace, FakeLaunchd(status=1)).run_all(list(workspace.plan(MORNING).values()))
    assert [r.ok for r in failing] == [True, False, False, False]
    stuck = FakeLaunchd(never_ends=True)
    results = runner_for(workspace, stuck).run_all(list(workspace.plan(MORNING).values()))
    assert not any(r.ok for r in results[1:])
    assert stuck.clock <= 9000 + 60 + 10


def test_calendar_slots_cover_weekday_aliases_lists_and_day_of_month():
    start, end = dt.datetime(2026, 3, 1), dt.datetime(2026, 3, 15)
    sundays = [dt.datetime(2026, 3, day, 3) for day in (1, 8)]
    assert catch_up.fires_between({"StartCalendarInterval": at(3, Weekday=0)}, start, end) == sundays
    assert catch_up.fires_between({"StartCalendarInterval": at(3, Weekday=7)}, start, end) == sundays
    assert catch_up.fires_between({"StartCalendarInterval": [at(4, Day=2)]}, start, end) == [dt.datetime(2026, 3, 2, 4)]
    assert len(catch_up.fires_between({"StartCalendarInterval": {"Minute": 5}}, start, start + dt.timedelta(days=1))) == 24
    assert catch_up.fires_between({"StartInterval": 60}, start, end) == []
