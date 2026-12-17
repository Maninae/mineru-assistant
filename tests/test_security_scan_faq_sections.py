"""Security scan S6/P3: the FAQ keeps the agent's unconfirmed proposals apart, holds no owner section,
and the instructions say an unconfirmed note never downgrades a finding."""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
REPO = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.faq_sections import PROPOSED_HEADING, section_text  # noqa: E402

TEMPLATE = (REPO / "engine" / "security" / "SECURITY-FAQ.md.template").read_text()
INSTRUCTIONS = (REPO / "engine" / "recurring" / "security-scan.md.template").read_text()


def test_template_has_the_proposed_section_and_daily_research_header():
    assert PROPOSED_HEADING in TEMPLATE and section_text(TEMPLATE, PROPOSED_HEADING).strip()
    assert "daily" in TEMPLATE.split("## Threats to watch for")[0].lower()


def test_instructions_say_unconfirmed_notes_never_downgrade_a_finding():
    lowered = INSTRUCTIONS.lower()
    assert "unconfirmed" in lowered and "never grounds for downgrading" in lowered
    assert PROPOSED_HEADING.lstrip("# ").lower() in lowered
