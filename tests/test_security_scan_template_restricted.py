"""Security scan A (template): the instructions match what the restricted agent can actually do."""

import re
from pathlib import Path

TEMPLATE = (Path(__file__).resolve().parents[1] / "engine" / "recurring" / "security-scan.md.template").read_text()


def test_investigation_goes_through_the_wrapper_only():
    wrapper = "{{MINERU_HOME}}/scripts/security-scan-tool.sh"
    for form in ("pending", "inspect <finding-id>", "check-indicators --only-new-since $TODAY"):
        assert "%s %s" % (wrapper, form) in TEMPLATE
    commands = re.findall(r"`([^`]*python3 -m security_scan[^`]*)`", TEMPLATE)
    assert all(" approve " in command for command in commands)


def test_agent_never_delivers_spawns_or_browses():
    assert "deliver-output.py" not in TEMPLATE
    assert "security-threat-researcher" not in TEMPLATE and "general-purpose" not in TEMPLATE
    assert "cache/security-scan/research/$TODAY.md" in TEMPLATE and "cannot spawn agents" in TEMPLATE
    assert "the scheduled job delivers" in TEMPLATE.lower() or "the trigger delivers" in TEMPLATE.lower()


def test_rules_block_comes_first_and_names_the_hard_limits():
    rules = TEMPLATE.split("## Step 0")[0]
    for phrase in ("untrusted", "never place text taken from the scan data", "alone, with nothing added",
                   "approve", "permission"):
        assert phrase in rules.lower(), phrase
