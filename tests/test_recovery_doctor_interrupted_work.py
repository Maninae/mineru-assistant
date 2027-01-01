"""Recovery doctor: interrupted subagents, undelivered answers, lost shell tasks, and the hook ledger."""

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from recovery_doctor import interrupted_work  # noqa: E402
from recovery_doctor.interrupted_work import RELAY, REPORT, RESUME  # noqa: E402
from recovery_doctor.settings import Settings  # noqa: E402

HOOK = SCRIPTS_DIR / "recovery_doctor" / "ledger_hook.py"
CRASH = 1_800_000_000.0
MAIN = "main-session"


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def user(ts, text):
    return {"type": "user", "timestamp": iso(ts), "cwd": "/work", "message": {"role": "user", "content": text}}


def tool_use(ts, name="Bash", stop_reason="tool_use", tool_id="t1", **tool_input):
    block = {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}
    return {"type": "assistant", "timestamp": iso(ts), "message": {"content": [block], "stop_reason": stop_reason}}


def tool_result(ts, text="ok"):
    return {"type": "user", "timestamp": iso(ts),
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": text}]}}


def answer(ts, text="All done."):
    return {"type": "assistant", "timestamp": iso(ts),
            "message": {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}}


def bookkeeping():
    return {"type": "attachment", "attachment": {"type": "hook_success"}}


def notification(ts, agent_id, status="completed", kind="user"):
    text = "<task-notification>\n<task-id>%s</task-id>\n<tool-use-id>tool-%s</tool-use-id>\n<status>%s</status>" % (
        agent_id, agent_id, status)
    if kind == "queue":
        return {"type": "queue-operation", "operation": "enqueue", "timestamp": iso(ts), "content": text}
    return user(ts, text)


class Projects:
    """A fake ~/.claude/projects with a main session, plus the doctor's settings."""

    def __init__(self, root):
        self.root = root
        self.settings = Settings(home=root / "ws", claude_projects_dir=root / "projects",
                                 main_session_state_file=root / "state.json")
        (root / "state.json").write_text(json.dumps({"session_id": MAIN}))
        self.session(MAIN, [])

    def write(self, path, rows, mtime):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        os.utime(path, (mtime, mtime))

    def session(self, session_id, rows):
        self.write(self.root / "projects" / "p" / (session_id + ".jsonl"), rows, CRASH - 1)

    def agent(self, agent_id, rows, session_id=MAIN, mtime=CRASH - 60, shape="background", **meta):
        folder = self.root / "projects" / "p" / session_id / "subagents"
        self.write(folder / ("agent-%s.jsonl" % agent_id), rows, mtime)
        (folder / ("agent-%s.meta.json" % agent_id)).write_text(
            json.dumps(dict({"description": "job " + agent_id, "requestShape": shape, "spawnDepth": 1}, **meta)))

    def ledger(self, *rows):
        self.settings.ledger_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.settings.ledger_file, "a") as handle:
            handle.writelines(json.dumps(row) + "\n" for row in rows)

    def scan(self, life_started=None, worktrees=()):
        found = interrupted_work.scan_agents(self.settings, CRASH, CRASH - 30, life_started, list(worktrees))
        return {agent.agent_id: agent for agent in found}


@pytest.fixture
def projects(tmp_path):
    return Projects(tmp_path)


WORKING = [user(CRASH - 500, "do it"), tool_use(CRASH - 70, command="cd /dev/repo-a/ && ls"), tool_result(CRASH - 61), bookkeeping()]


def test_cut_off_background_agent_is_resumed_without_any_ledger(projects):
    projects.agent("a1", WORKING)
    agent = projects.scan(worktrees=["/dev/repo", "/dev/repo-a"])["a1"]
    assert (agent.handling, agent.description, agent.cwd) == (RESUME, "job a1", "/work")
    assert agent.worktree == "/dev/repo-a"


def test_finished_and_delivered_agent_is_not_mentioned(projects):
    projects.agent("a1", [user(CRASH - 500, "x"), answer(CRASH - 62), bookkeeping()])
    projects.session(MAIN, [notification(CRASH - 61, "a1", kind="queue"), notification(CRASH - 60, "a1")])
    assert projects.scan() == {}


def test_finished_but_undelivered_answer_is_relayed_not_resumed(projects):
    projects.agent("a1", [user(CRASH - 500, "x"), answer(CRASH - 62)])
    projects.session(MAIN, [notification(CRASH - 61, "a1", kind="queue")])  # queued, never reached the model
    assert projects.scan()["a1"].handling == RELAY


def test_agent_killed_on_purpose_is_left_alone(projects):
    projects.agent("a1", WORKING)
    projects.session(MAIN, [notification(CRASH - 50, "a1", "killed")])
    assert projects.scan() == {}


def test_ledger_stop_event_covers_an_unfinished_looking_transcript_but_a_later_resume_does_not(projects):
    projects.agent("a1", WORKING)
    projects.ledger({"ts": iso(CRASH - 55), "event": "stop", "agent_id": "a1"})
    assert projects.scan() == {}
    projects.ledger({"ts": iso(CRASH - 50), "event": "start", "agent_id": "a1"})
    assert projects.scan()["a1"].handling == RESUME


def test_opt_out_comes_from_the_prompt_or_the_ledger_and_survives_a_resume(projects):
    projects.agent("a1", [user(CRASH - 500, "buy it [no-auto-resume]")] + WORKING[1:])
    projects.agent("a2", WORKING)
    projects.ledger({"event": "start", "agent_id": "a2", "auto_resume": False}, {"event": "start", "agent_id": "a2"})
    found = projects.scan()
    assert found["a1"].handling == found["a2"].handling == REPORT
    assert "opted out" in found["a1"].reason


def test_marker_inside_a_tool_result_is_not_an_opt_out(projects):
    projects.agent("a1", [user(CRASH - 500, "go"), tool_result(CRASH - 61, "docs say [no-auto-resume]")])
    assert projects.scan()["a1"].handling == RESUME


@pytest.mark.parametrize("call", [
    tool_use(CRASH - 90, command="imsg send --to x --text y"),
    tool_use(CRASH - 90, command="bin/gog-firewall gmail drafts send abc"),
    tool_use(CRASH - 90, name="mcp__mail__send_message", to="x"),
    tool_use(CRASH - 90, command="~/bin/browser action=act targetId=t kind=click ref=e9"),
    tool_use(CRASH - 90, command="browser '{\"action\": \"act\", \"kind\": \"click\"}'"),
    tool_use(CRASH - 90, command="curl -s -X POST https://api.example.com/orders"),
    tool_use(CRASH - 90, command="bin/mylo-send --kind task x.md"),
    tool_use(CRASH - 90, command="osascript -e 'tell application \"Messages\" to send \"x\"'"),
    tool_use(CRASH - 90, command="gh issue comment 3 --body hi"),
    tool_use(CRASH - 90, command="scripts/deliver-output.py x.md --imessage-keychain someone"),
    tool_use(CRASH - 90, name="mcp__calendar__respond_to_event", eventId="x"),
    tool_use(CRASH - 90, name="mcp__playwright__browser_click", ref="e1"),
])
def test_agent_that_already_sent_something_is_never_auto_resumed(projects, call):
    projects.agent("a1", [user(CRASH - 500, "go"), call, tool_result(CRASH - 61)])
    agent = projects.scan()["a1"]
    assert agent.handling == REPORT and "sends or deletes" in agent.reason


def test_reading_the_web_or_local_http_is_not_sending(projects):
    projects.agent("a1", [user(CRASH - 500, "go"), tool_use(CRASH - 90, command="browser action=snapshot targetId=t"),
                          tool_use(CRASH - 89, command="curl -s https://example.com/x"),
                          tool_use(CRASH - 88, command="curl -X POST http://127.0.0.1:8000/x"), tool_result(CRASH - 61)])
    assert projects.scan()["a1"].handling == RESUME


def test_foreground_nested_and_foreign_agents_are_reported_only(projects):
    projects.agent("fg", WORKING, shape="foreground")
    projects.agent("nested", WORKING, spawnDepth=2)
    projects.agent("other", WORKING, session_id="elsewhere")
    projects.agent("other-old", WORKING, session_id="elsewhere", mtime=CRASH - 7200)
    found = projects.scan()
    assert set(found) == {"fg", "nested", "other"}
    assert {agent.handling for agent in found.values()} == {REPORT}


def test_only_the_life_that_just_ended_and_at_most_24_hours(projects):
    projects.agent("old", WORKING, mtime=CRASH - 25 * 3600)
    projects.agent("earlier-life", WORKING, mtime=CRASH - 7200)
    projects.agent("survivor", WORKING, mtime=CRASH + 5)
    assert set(projects.scan(life_started=CRASH - 3600)) == set()
    assert set(projects.scan()) == {"earlier-life"}


def test_unknown_main_session_resumes_nothing(projects):
    (projects.root / "state.json").write_text("{}")
    projects.agent("a1", WORKING)
    assert projects.scan()["a1"].handling == REPORT


def test_truncated_last_line_from_a_power_cut_is_tolerated(projects):
    projects.agent("a1", WORKING)
    path = projects.root / "projects" / "p" / MAIN / "subagents" / "agent-a1.jsonl"
    with open(path, "a") as handle:
        handle.write('{"type": "assistant", "mess')
    os.utime(path, (CRASH - 60, CRASH - 60))
    assert projects.scan()["a1"].handling == RESUME


def test_background_shell_task_without_a_notification_is_lost(projects):
    def shell(ts, tool_id):
        return tool_use(ts, tool_id=tool_id, run_in_background=True, command="sleep 9", description="wait " + tool_id)
    projects.session(MAIN, [shell(CRASH - 100, "tool-done"), shell(CRASH - 90, "tool-lost"), notification(CRASH - 80, "done")])
    lost = interrupted_work.scan_shell_tasks(projects.settings, CRASH, CRASH - 30, None)
    assert [task.description for task in lost] == ["wait tool-lost"]


# --- the hook ---------------------------------------------------------------------------

def run_hook(home, payload):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.run([sys.executable, str(HOOK)], input=text, capture_output=True, text=True,
                          env=dict(os.environ, MINERU_HOME=str(home)), timeout=20)


def payload(tmp_path, event, **extra):
    return dict({"session_id": MAIN, "transcript_path": str(tmp_path / "p" / (MAIN + ".jsonl")), "cwd": "/work",
                 "hook_event_name": event, "agent_id": "abc", "agent_type": "general-purpose"}, **extra)


def test_hook_writes_start_and_stop_lines_and_never_the_content(tmp_path):
    folder = tmp_path / "p" / MAIN / "subagents"
    folder.mkdir(parents=True)
    (folder / "agent-abc.meta.json").write_text(json.dumps({"description": "Order parts", "requestShape": "background"}))
    (folder / "agent-abc.jsonl").write_text(json.dumps(user(CRASH, "secret plan [no-auto-resume]")) + "\n")
    for event in (payload(tmp_path, "SubagentStart"), payload(tmp_path, "SubagentStop", last_assistant_message="private")):
        result = run_hook(tmp_path / "ws", event)
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    text = (tmp_path / "ws" / "cache" / "recovery" / "subagents.jsonl").read_text()
    start, stop = [json.loads(line) for line in text.splitlines()]
    assert (start["event"], start["description"], start["shape"], start["auto_resume"]) == (
        "start", "Order parts", "background", False)
    assert (stop["event"], stop["agent_id"], stop["result"]) == ("stop", "abc", "completed")
    assert "private" not in text and "secret plan" not in text


def test_hook_before_the_files_exist_leaves_unknowns_out(tmp_path):
    run_hook(tmp_path, payload(tmp_path, "SubagentStart"))
    line = json.loads((tmp_path / "cache" / "recovery" / "subagents.jsonl").read_text())
    assert "auto_resume" not in line and "description" not in line


@pytest.mark.parametrize("bad", ["", "not json", "[]", '{"hook_event_name": "SubagentStop"}', '{"hook_event_name": "Stop", "agent_id": "x"}'])
def test_hook_always_exits_zero_and_silent(tmp_path, bad):
    result = run_hook(tmp_path, bad)
    assert (result.returncode, result.stdout) == (0, "")
    assert not (tmp_path / "cache" / "recovery" / "subagents.jsonl").exists()


def test_hook_survives_an_unwritable_home(tmp_path):
    (tmp_path / "file").write_text("x")
    assert run_hook(tmp_path / "file", payload(tmp_path, "SubagentStart")).returncode == 0
