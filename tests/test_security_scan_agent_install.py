"""Security scan A: the agent definitions declare the restricted tool lists, and the wrapper accepts only
its three forms (the install pass is tested in test_install_claude_agents.py, which needs the dev venv)."""

import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
WRAPPER = REPO / "scripts" / "security-scan-tool.sh"
AGENTS = REPO / "engine" / "claude-agents"


def frontmatter(path):
    """Frontmatter key -> value of an agent definition."""
    text = path.read_text().split("---")[1]
    return {line.split(":", 1)[0].strip(): line.split(":", 1)[1].strip() for line in text.strip().splitlines() if ":" in line}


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
