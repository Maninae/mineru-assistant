"""Subagents and background shell commands the incident cut off, sorted by who handles them.

Python 3.9 compatible, read-only.

A subagent counts as interrupted when it stopped writing before the crash, during the life that
just ended (at most 24 h back), its last message is not a final answer, and nobody was told it
ended (no later stop event in the hook ledger, no later completed/killed notification). Agents of
other sessions are listed only when they were active in the last half hour.

| Handling | Which |
|---|---|
| resume | background subagent of the main session, not opted out, no send/delete in its history |
| relay | finished, but its answer never reached the main session |
| report | everything else, with the reason |

The ledger only adds facts; with no ledger the transcript and meta files decide alone.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from recovery_doctor.files import read_json, read_jsonl
from recovery_doctor.settings import INTERRUPTED_WORK_WINDOW_SECONDS, Settings
from recovery_doctor.transcripts import AgentTranscript, SessionRecord, parse_ts, read_agent_transcript, read_session

RESUME = "resume"
RELAY = "relay"
REPORT = "report"
BACKGROUND_SHAPE = "background"
# A stop event or notification written this much before the last transcript row still covers it.
STOP_SLACK_SECONDS = 5.0
# Other sessions are only worth a line when they were busy right up to the incident.
OTHER_SESSION_RECENT_SECONDS = 1800


@dataclass
class InterruptedAgent:
    """One subagent the report has to mention."""

    agent_id: str
    session_id: str
    description: str
    handling: str
    reason: str = ""
    last_active_ts: Optional[float] = None
    cwd: str = ""
    worktree: str = ""


@dataclass
class LostShellTask:
    """A background shell command that never reported back."""

    description: str
    command: str
    started_ts: float


@dataclass
class InterruptedWork:
    """Everything the scan found."""

    agents: List[InterruptedAgent] = field(default_factory=list)
    shell_tasks: List[LostShellTask] = field(default_factory=list)

    def handled_by(self, handling: str) -> List[InterruptedAgent]:
        """Agents with one handling."""
        return [agent for agent in self.agents if agent.handling == handling]


def read_ledger(settings: Settings) -> Dict[str, Dict[str, Any]]:
    """agent id -> merged start facts plus `stop_ts` (newest stop after the newest start)."""
    merged = {}  # type: Dict[str, Dict[str, Any]]
    previous_generation = Path(str(settings.ledger_file) + ".1")
    for row in read_jsonl(previous_generation) + read_jsonl(settings.ledger_file):
        agent_id = str(row.get("agent_id") or "")
        facts = merged.setdefault(agent_id, {})
        if row.get("event") == "start":
            opted_out = facts.get("auto_resume") is False  # a resumed agent keeps its opt-out
            facts.update(row)
            facts.pop("stop_ts", None)
            if opted_out:
                facts["auto_resume"] = False
        elif row.get("event") == "stop":
            facts["stop_ts"] = parse_ts(row.get("ts"))
    return merged


def main_session_id(settings: Settings) -> str:
    """The chat daemon's current session id ("" when unknown)."""
    return str(read_json(settings.main_session_state_file).get("session_id") or "")


def told_it_ended(agent_id: str, last_ts: Optional[float], facts: Dict[str, Any], session: SessionRecord) -> bool:
    """A stop event or any notification at or after the agent's last message."""
    after = (last_ts or 0.0) - STOP_SLACK_SECONDS
    stop_ts = facts.get("stop_ts")
    if stop_ts is not None and stop_ts >= after:
        return True
    return any(entry.ts >= after for entry in session.notifications.get(agent_id, []))


def answer_was_delivered(agent_id: str, last_ts: Optional[float], session: SessionRecord) -> bool:
    """True when a later notification reached the session itself, not just its queue."""
    after = (last_ts or 0.0) - STOP_SLACK_SECONDS
    return any(entry.delivered and entry.ts >= after for entry in session.notifications.get(agent_id, []))


def handling_for(
    agent: InterruptedAgent, transcript: AgentTranscript, meta: Dict[str, Any], facts: Dict[str, Any], main_session: str,
) -> None:
    """Set resume or report (with the reason) on an unfinished agent."""
    reason = ""
    depth = meta.get("spawnDepth")
    if not main_session:
        reason = "the main session id is unknown"
    elif agent.session_id != main_session:
        reason = "it belongs to another Claude session"
    elif meta.get("requestShape", facts.get("shape")) != BACKGROUND_SHAPE:
        reason = "foreground agent; the turn that started it runs again"
    elif isinstance(depth, int) and depth > 1:
        reason = "started by another subagent, which is the one to resume"
    elif transcript.opted_out or facts.get("auto_resume") is False:
        reason = "opted out of auto-resume"
    elif transcript.used_outbound_tool:
        reason = "it already used a tool that sends or deletes; check what went out first"
    agent.handling, agent.reason = (REPORT, reason) if reason else (RESUME, "")


def likely_worktree(tool_text: str, worktrees: List[str]) -> str:
    """The known worktree its tool calls name most often (longest path wins a tie)."""
    counts = [(sum(tool_text.count(path + end) for end in ("/", " ", '"', "\\", ";", "&")), len(path), path)
              for path in worktrees]
    best = max(counts) if counts else (0, 0, "")
    return best[2] if best[0] > 0 else ""


def scan_agents(
    settings: Settings, killed_before_ts: float, stopped_ts: float, life_started_ts: Optional[float],
    worktrees: List[str],
) -> List[InterruptedAgent]:
    """Every subagent the incident cut off, newest first."""
    earliest = max(stopped_ts - INTERRUPTED_WORK_WINDOW_SECONDS, life_started_ts or 0.0)
    ledger = read_ledger(settings)
    main_session = main_session_id(settings)
    sessions = {}  # type: Dict[Path, SessionRecord]
    found = []  # type: List[InterruptedAgent]
    for path in settings.claude_projects_dir.glob("*/*/subagents/agent-*.jsonl"):
        try:
            last_write = path.stat().st_mtime
        except OSError:
            continue
        if not earliest <= last_write < killed_before_ts:
            continue
        agent_id = path.stem[len("agent-"):]
        transcript = read_agent_transcript(path)
        session_dir = path.parent.parent
        if session_dir not in sessions:
            sessions[session_dir] = read_session(session_dir.with_suffix(".jsonl"))
        session, facts = sessions[session_dir], ledger.get(agent_id, {})
        meta = read_json(path.with_suffix(".meta.json"))
        agent = InterruptedAgent(
            agent_id=agent_id, session_id=session_dir.name, handling=REPORT,
            description=str(meta.get("description") or facts.get("description") or "(no description)"),
            last_active_ts=last_write, cwd=transcript.cwd or str(facts.get("cwd") or ""),
            worktree=likely_worktree(transcript.tool_text, worktrees))
        if transcript.finished:
            undelivered = (agent.session_id == main_session and meta.get("requestShape") == BACKGROUND_SHAPE
                           and not answer_was_delivered(agent_id, transcript.last_message_ts, session))
            if not undelivered:
                continue
            agent.handling = RELAY
        elif told_it_ended(agent_id, transcript.last_message_ts, facts, session):
            continue
        else:
            if agent.session_id != main_session and last_write < stopped_ts - OTHER_SESSION_RECENT_SECONDS:
                continue
            handling_for(agent, transcript, meta, facts, main_session)
        found.append(agent)
    return sorted(found, key=lambda agent: agent.last_active_ts or 0.0, reverse=True)


def scan_shell_tasks(
    settings: Settings, killed_before_ts: float, stopped_ts: float, life_started_ts: Optional[float],
) -> List[LostShellTask]:
    """Main-session background shell commands with no completion notification."""
    main_session = main_session_id(settings)
    if not main_session:
        return []
    earliest = max(stopped_ts - INTERRUPTED_WORK_WINDOW_SECONDS, life_started_ts or 0.0)
    lost = []  # type: List[LostShellTask]
    for path in settings.claude_projects_dir.glob("*/%s.jsonl" % main_session):
        session = read_session(path)
        for tool_use_id, task in session.shell_tasks.items():
            if earliest <= task["ts"] < killed_before_ts and tool_use_id not in session.notifications:
                lost.append(LostShellTask(task["description"], task["command"], task["ts"]))
    return sorted(lost, key=lambda task: task.started_ts)
