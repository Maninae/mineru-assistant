"""Install pass: engine agent definitions are linked into `<workspace>/.claude/agents/`."""

from pathlib import Path

from mineru_cli.install import build_plan
from mineru_cli.install.plan_types import HydrationActionKind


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
