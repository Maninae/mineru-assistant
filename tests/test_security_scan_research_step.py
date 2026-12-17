"""Security scan S5: threat research is its own restricted trigger step, and the reviewer cannot spawn agents.

- The reviewer has no Agent tool and no web tools (definition, --tools, and settings all agree).
- Research runs BEFORE the review as a separate `claude` call: web tools only, no settings sources,
  a fixed prompt from scripts/security_scan/research_prompt.md (only a date is filled in, no scan
  data), an empty working folder. Its stdout is sanitized and capped into
  cache/security-scan/research/<date>.md; a failure or timeout writes a note and never blocks the review.
"""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
REPO = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan.agent_permissions import SESSION_TOOLS, agent_cli_arguments, agent_settings  # noqa: E402
from security_scan.research_step import (  # noqa: E402
    MAX_RESEARCH_LINES,
    RESEARCH_PROMPT_FILE,
    captured_research_text,
    filled_research_prompt,
    research_cli_arguments,
    research_settings,
)
from security_scan_trigger_harness import make_workspace, read_or_empty, run_trigger  # noqa: E402

REVIEWER_DEFINITION = REPO / "engine" / "claude-agents" / "security-scan-reviewer.md"
TODAY_GLOB = "cache/security-scan/research/*.md"


def test_reviewer_has_no_agent_or_web_tools(tmp_path):
    assert "\ntools: Read, Edit, Write, Bash\n" in REVIEWER_DEFINITION.read_text()
    assert not (REPO / "engine" / "claude-agents" / "security-threat-researcher.md").exists()
    assert SESSION_TOOLS == "Read,Edit,Write,Bash"
    settings = agent_settings(tmp_path / "ws", "2026-01-02", tmp_path / "home")
    allow, deny = settings["permissions"]["allow"], settings["permissions"]["deny"]
    assert not [rule for rule in allow if rule.startswith(("Agent", "Web"))]
    assert {"Agent", "WebSearch", "WebFetch"} <= set(deny)
    assert agent_cli_arguments(tmp_path / "s.json")[agent_cli_arguments(tmp_path / "s.json").index("--tools") + 1] == SESSION_TOOLS


def test_research_invocation_is_web_only(tmp_path):
    settings = research_settings(tmp_path / "ws", tmp_path / "home")
    assert settings["permissions"]["allow"] == ["WebSearch"]
    assert {"Read", "Edit", "Write", "Bash", "Agent", "WebFetch"} <= set(settings["permissions"]["deny"])
    assert settings["disableAllHooks"] is True and settings["autoMemoryEnabled"] is False
    assert "%s/.claude/CLAUDE.md" % (tmp_path / "home") in settings["claudeMdExcludes"]
    arguments = research_cli_arguments(tmp_path / "r.json")
    for flag in ("--setting-sources=", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in arguments
    assert arguments[arguments.index("--tools") + 1] == "WebSearch"
    assert "--agent" not in arguments and "bypassPermissions" not in arguments


def test_prompt_is_the_fixed_file_with_only_a_date_filled_in():
    template = RESEARCH_PROMPT_FILE.read_text()
    assert "WebFetch" not in template and "read web pages" not in template
    prompt = filled_research_prompt("2026-01-20")
    assert "2026-01-06" in prompt and prompt == template.replace("{SINCE}", "2026-01-06")


def test_capture_sanitizes_caps_and_notes_failures():
    raw = "- Campaign `x` \u202e (2026-01-10) https://vendor.example/a\x1b[31m\n" * (MAX_RESEARCH_LINES + 50)
    text = captured_research_text(raw, "2026-01-20", 0)
    assert "`" not in text and "\u202e" not in text and "\x1b" not in text
    assert text.count("Campaign") <= MAX_RESEARCH_LINES and "untrusted" in text.splitlines()[0]
    assert "research step failed today (exit 7)" in captured_research_text("", "2026-01-20", 7)
    assert "produced nothing" in captured_research_text("  \n", "2026-01-20", 0)


def test_trigger_runs_research_before_the_review_and_stores_it(tmp_path):
    workspace = make_workspace(tmp_path)
    run_trigger(tmp_path, workspace, 'ls "$W/cache/security-scan/research/" > "%s/seen-by-review.txt"\n' % tmp_path)
    record = (tmp_path / "research-record.txt").read_text().splitlines()
    arguments = [line[4:] for line in record if line.startswith("ARG:")]
    assert record[0].endswith("cache/security-scan/research-home")
    assert "--setting-sources=" in arguments and arguments[arguments.index("--tools") + 1] == "WebSearch"
    assert "Find macOS malware" in arguments[-1] and str(workspace) not in arguments[-1]
    stored = list(workspace.glob(TODAY_GLOB))
    assert len(stored) == 1 and "Example campaign" in stored[0].read_text()
    assert stored[0].name in read_or_empty(tmp_path / "seen-by-review.txt")


def test_research_failure_or_timeout_does_not_block_the_review(tmp_path):
    for case, body, env in (("fail", "exit 7", {}), ("hang", "sleep 60", {"SECURITY_SCAN_RESEARCH_TIMEOUT_SECONDS": "3"})):
        case_path = tmp_path / case
        case_path.mkdir()
        workspace = make_workspace(case_path)
        run_trigger(case_path, workspace, "true\n", research_body=body, extra_env=env)
        assert (case_path / "agent-record.txt").exists(), case
        assert "research step failed today" in list(workspace.glob(TODAY_GLOB))[0].read_text()
