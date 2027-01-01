"""Recovery doctor: service kickstarts, preconditions (Tailscale, volumes), and foreground apps."""

import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from health_watchdog.subprocess_deadline import CommandOutcome  # noqa: E402
from recovery_doctor import app_state, preconditions, services  # noqa: E402
from recovery_doctor.launchd_table import LaunchdRow, parse_launchctl_table  # noqa: E402
from recovery_doctor.settings import AppSpec, ServiceSpec, Settings  # noqa: E402

OK = CommandOutcome([], "ok", 0)
WEB = ServiceSpec("com.example.web", "web", "http://127.0.0.1:1/", restart_if_unresponsive=True)
BOT = ServiceSpec("com.example.bot", "bot")


class Services:
    """Scriptable launchd: kickstarting a label brings it up unless it is broken."""

    def __init__(self, table, answers=True, broken=()):
        self.rows, self.answering, self.broken, self.starts, self.claimed = dict(table), answers, broken, [], set()

    def claim(self, label):
        fresh = label not in self.claimed
        self.claimed.add(label)
        return fresh

    def start(self, label, kill_first):
        self.starts.append((label, kill_first))
        if label not in self.broken:
            self.rows[label] = LaunchdRow(99, 0)
            self.answering = True
        return OK

    def recover(self, specs, dry_run=False):
        return services.ServiceRecovery(
            self.claim, dry_run, read_table=lambda: self.rows, answers=lambda url: self.answering,
            start=self.start, sleep=lambda seconds: None).recover(specs)


def test_launchctl_table_parsing():
    rows = parse_launchctl_table("PID\tStatus\tLabel\n12\t0\ta.b\n-\t-9\tc.d\nbroken\n")
    assert rows == {"a.b": LaunchdRow(12, 0), "c.d": LaunchdRow(None, -9)}


def test_down_service_gets_one_kickstart_and_healthy_ones_none():
    world = Services({WEB.label: LaunchdRow(5, 0), BOT.label: LaunchdRow(None, 1)})
    results = world.recover([WEB, BOT])
    assert world.starts == [(BOT.label, False)]
    assert all(result.healthy for result in results)


def test_service_that_stays_down_is_reported_and_never_kicked_twice():
    world = Services({BOT.label: LaunchdRow(None, 1)}, broken=(BOT.label,))
    assert not world.recover([BOT])[0].healthy
    again = world.recover([BOT])[0]
    assert len(world.starts) == 1 and "already kickstarted" in again.action


def test_unresponsive_service_restarts_only_when_configured():
    quiet = ServiceSpec("com.example.quiet", "quiet", "http://127.0.0.1:2/")
    world = Services({WEB.label: LaunchdRow(5, 0), quiet.label: LaunchdRow(6, 0)}, answers=False)
    results = world.recover([WEB, quiet])
    assert world.starts == [(WEB.label, True)]
    assert results[1].action == ""


def test_unloaded_label_and_dry_run_start_nothing():
    world = Services({WEB.label: LaunchdRow(None, 0)})
    results = world.recover([WEB, BOT], dry_run=True)
    assert world.starts == [] and world.claimed == set()
    assert results[0].action == "would kickstart once" and results[1].state == services.NOT_LOADED


# --- preconditions ----------------------------------------------------------------------

class Commands:
    """Fake nc / tailscale / mount."""

    def __init__(self, tailscale="Stopped", network=True, mounted=True, up_works=True):
        self.state, self.network, self.mounted, self.up_works, self.calls = tailscale, network, mounted, up_works, []

    def __call__(self, argv, deadline):
        self.calls.append(argv)
        if argv[0].endswith("nc"):
            return CommandOutcome(argv, "ok", 0 if self.network else 1)
        if argv[0].endswith("mount"):
            return CommandOutcome(argv, "ok", 0, "/dev/disk9s1 on /Volumes/bulk drive (apfs, local)\n" if self.mounted else "")
        if argv[1:] == ["up"]:
            self.state = "Running" if self.up_works else self.state
            return OK
        # the real CLI exits 1 when stopped and still prints the JSON
        return CommandOutcome(argv, "ok", 0 if self.state == "Running" else 1, json.dumps({"BackendState": self.state}))


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def wait(commands, dry_run=False, bring_up=True):
    settings = Settings(home=Path("/nowhere"), tailscale_bin="/bin/ts", bring_up_tailscale=bring_up,
                        required_volumes=("/Volumes/bulk drive",), network_probe_host="example.com")
    clock = Clock()
    return preconditions.wait_for_preconditions(settings, dry_run, run=commands, sleep=clock.sleep, clock=clock), clock


def test_stopped_tailscale_is_brought_up_once_without_flags():
    commands = Commands()
    report, clock = wait(commands)
    assert report.missing == [] and clock.now == 0
    assert commands.calls.count(["/bin/ts", "up"]) == 1
    assert any("was stopped" in note for note in report.notes)


def test_tailscale_that_stays_stopped_is_tried_once_and_reported_after_the_budget():
    commands = Commands(up_works=False)
    report, clock = wait(commands)
    assert report.missing == ["Tailscale (Stopped)"] and clock.now >= 600
    assert commands.calls.count(["/bin/ts", "up"]) == 1


def test_login_needed_opt_out_and_dry_run_never_run_up():
    for commands, kwargs in ((Commands("NeedsLogin"), {}), (Commands(), {"bring_up": False}), (Commands(), {"dry_run": True})):
        report, _ = wait(commands, **kwargs)
        assert ["/bin/ts", "up"] not in commands.calls and report.missing


def test_missing_network_and_volume_are_named():
    report, _ = wait(Commands("Running", network=False, mounted=False))
    assert report.missing == ["network", "volume /Volumes/bulk drive"]


def test_serve_targets_include_services():
    status = {"Web": {"host:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:5195"}, "/x": {"Text": "no"}}}},
              "Services": {"svc:cam": {"Web": {"cam:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:1985"}}}}}}}
    targets = preconditions.serve_targets(status)
    assert targets == {"host:8443": "http://127.0.0.1:5195", "cam:443": "http://127.0.0.1:1985"}
    assert services.unanswered_serve_ports(targets, lambda url: url.endswith("5195")) == ["443 -> http://127.0.0.1:1985"]


def test_tailscale_runs_as_a_cli_without_a_terminal(tmp_path, monkeypatch):
    """Under launchd the macOS app binary tries to start its GUI unless TAILSCALE_BE_CLI is set."""
    monkeypatch.delenv("TAILSCALE_BE_CLI", raising=False)
    binary = tmp_path / "ts"
    binary.write_text("#!/bin/sh\n[ \"$TAILSCALE_BE_CLI\" = 1 ] || exit 1\necho '{\"BackendState\": \"Running\"}'\n")
    binary.chmod(0o755)
    report = preconditions.wait_for_preconditions(
        Settings(home=tmp_path, tailscale_bin=str(binary)), dry_run=True)
    assert report.tailscale_state == "Running" and report.missing == []
    assert preconditions.read_serve_targets(str(binary)) == {}


def test_model_network_wait_is_bounded_and_needs_every_host():
    settings = Settings(home=Path("/nowhere"), network_probe_host="chat.example")
    clock, hosts = Clock(), []

    def run(argv, deadline):
        hosts.append(argv[-2])
        return CommandOutcome(argv, "ok", 0 if clock.now >= 90 else 1)
    up, waited = preconditions.wait_for_model_network(settings, False, run=run, sleep=clock.sleep, clock=clock)
    assert up and waited == 90 and {"chat.example", preconditions.MODEL_API_HOST} <= set(hosts)
    down = CommandOutcome([], "ok", 1)
    clock = Clock()
    up, waited = preconditions.wait_for_model_network(
        settings, False, run=lambda argv, deadline: down, sleep=clock.sleep, clock=clock)
    assert not up and waited <= preconditions.NETWORK_EXTRA_WAIT_SECONDS + 60


# --- apps ---------------------------------------------------------------------------------

def app(tmp_path, state=None, **changes):
    spec = AppSpec("Game", ["/bin/start", "start"], state_file=tmp_path / "state.json",
                   result_files=[tmp_path / "result.out"],
                   report_only_flags={"queue": "party queue", "boost": "boost"}, **changes)
    if state is not None:
        spec.state_file.write_text(json.dumps(state))
    return spec


def test_app_online_only_when_its_own_result_says_so(tmp_path):
    spec = app(tmp_path)
    for exit_code, expected in ((0, app_state.ONLINE), (10, app_state.NOT_CONFIRMED)):
        def run(argv, deadline, code=exit_code):
            (tmp_path / "result.out").write_text("noise\n" + json.dumps({"exit_code": code}))
            return OK
        assert app_state.AppStart(spec, False, 0.0, run=run).result(5).state == expected


def test_stale_result_file_is_not_this_runs_result(tmp_path):
    (tmp_path / "result.out").write_text(json.dumps({"exit_code": 0}))
    started = (tmp_path / "result.out").stat().st_mtime + 100
    assert app_state.AppStart(app(tmp_path), False, started, run=lambda a, d: OK).result(5).state == app_state.NOT_CONFIRMED


def test_logged_out_app_and_dry_run_start_nothing_and_flags_are_only_reported(tmp_path):
    def forbidden(argv, deadline):
        raise AssertionError("must not run")
    state = {"logged_in": False, "queue": {"on": True, "name": "Rift"}, "boost": False}
    result = app_state.AppStart(app(tmp_path, state), False, 0.0, run=forbidden).result(0)
    assert result.state == app_state.SKIPPED_OFF and result.flags == ["party queue (Rift)"]
    assert app_state.AppStart(app(tmp_path, {"logged_in": True}), True, 0.0, run=forbidden).result(0).state == app_state.WOULD_START


def test_state_writer_merges_keys(tmp_path):
    path = tmp_path / "s" / "state.json"
    app_state.set_state_value(path, "logged_in", "true")
    app_state.set_state_value(path, "mode", "hunting")
    state = json.loads(path.read_text())
    assert state["logged_in"] is True and state["mode"] == "hunting" and state["updated"].endswith("Z")
