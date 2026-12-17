"""Security scan A: the review and research agent definitions install into `<workspace>/.claude/agents/`,
the definitions declare the restricted tool lists, and the wrapper accepts only its three forms."""

import subprocess
from pathlib import Path

import pytest

from mineru_cli.install import build_plan
from mineru_cli.install.plan_types import HydrationActionKind

REPO = Path(__file__).resolve().parents[1]
WRAPPER = REPO / "scripts" / "security-scan-tool.sh"
AGENTS = REPO / "engine" / "claude-agents"


def frontmatter(path):
    """Frontmatter key -> value of an agent definition."""
    text = path.read_text().split("---")[1]
    return {line.split(":", 1)[0].strip(): line.split(":", 1)[1].strip() for line in text.strip().splitlines() if ":" in line}


def test_agent_definitions_are_planned_into_dot_claude_agents(tmp_path):
    clone = tmp_path / "clone"
    engine = clone / "engine"
    (engine / "claude-agents").mkdir(parents=True)
    (engine / "claude-agents" / "example-agent.md").write_text("---\nname: example-agent\n---\n")
    profile = tmp_path / "profile"
    profile.mkdir()
    plan = build_plan(engine_root=engine, target_root=tmp_path / "target", context={}, profile_root=profile,
                      engine_clone_root=clone)
    target = tmp_path / "target"
    links = [action for action in plan.actions if action.kind == HydrationActionKind.SYMLINK]
    assert any(action.dest == target / ".claude" / "agents" / "example-agent.md"
               and action.source == engine / "claude-agents" / "example-agent.md" for action in links)
    assert any(action.kind == HydrationActionKind.MKDIR and action.dest == target / ".claude" / "agents" for action in plan.actions)
    assert not any(action.dest == target / "claude-agents" for action in plan.actions)


def test_shipped_definitions_restrict_tools_and_inherit_the_model():
    researcher = frontmatter(AGENTS / "security-threat-researcher.md")
    reviewer = frontmatter(AGENTS / "security-scan-reviewer.md")
    assert researcher["tools"] == "WebSearch, WebFetch" and researcher["model"] == "inherit"
    assert reviewer["tools"] == "Read, Edit, Write, Bash, Agent(security-threat-researcher)" and reviewer["model"] == "inherit"


@pytest.mark.parametrize("arguments", [
    [], ["approve", "--all", "--note", "x"], ["init"], ["scan"], ["pending", "extra"], ["pending;id"],
    ["inspect", "a-0123;touch x"], ["inspect", "A-0123456789AB"], ["inspect", "a-0123456789ab", "x"],
    ["check-indicators", "--only-new-since", "2026-01-01; id"], ["check-indicators", "--since", "2026-01-01"],
    ["check-indicators", "x"], ["verify-agent-writes", "--backup", "/"],
])
def test_wrapper_rejects_every_other_form_before_python_starts(arguments):
    completed = subprocess.run(["/bin/bash", str(WRAPPER)] + arguments, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 2 and "rejected" in completed.stderr


def test_wrapper_runs_with_an_emptied_environment_from_root(tmp_path):
    text = WRAPPER.read_text()
    assert "exec /usr/bin/env -i" in text and "cd / " in text
