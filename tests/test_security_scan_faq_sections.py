"""Security scan S6: the FAQ separates owner-confirmed notes from the agent's unconfirmed proposals,
and `approve --note` is the only writer of the confirmed section."""

import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
REPO = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

from security_scan.faq_sections import (  # noqa: E402
    CONFIRMED_HEADING,
    PROPOSED_HEADING,
    append_owner_note,
    section_text,
)

TEMPLATE = (REPO / "engine" / "security" / "SECURITY-FAQ.md.template").read_text()
INSTRUCTIONS = (REPO / "engine" / "recurring" / "security-scan.md.template").read_text()


def test_template_has_both_machine_sections_and_daily_research_header():
    assert CONFIRMED_HEADING in TEMPLATE and PROPOSED_HEADING in TEMPLATE
    assert TEMPLATE.index(CONFIRMED_HEADING) < TEMPLATE.index(PROPOSED_HEADING)
    assert "daily" in TEMPLATE.split("## Threats to watch for")[0].lower()


def test_owner_note_lands_only_in_the_confirmed_section(tmp_path):
    faq = tmp_path / "SECURITY-FAQ.md"
    faq.write_text(TEMPLATE)
    proposed_before = section_text(faq.read_text(), PROPOSED_HEADING)
    append_owner_note(faq, "2026-01-02", ["a-0123456789ab"], "the hook\\n## is mine")
    text = faq.read_text()
    confirmed = section_text(text, CONFIRMED_HEADING)
    assert "2026-01-02" in confirmed and "a-0123456789ab" in confirmed and "is mine" in confirmed
    assert "\n## is mine" not in text
    assert section_text(text, PROPOSED_HEADING) == proposed_before


def test_instructions_say_unconfirmed_notes_never_downgrade_a_finding():
    lowered = INSTRUCTIONS.lower()
    assert "unconfirmed" in lowered and "never grounds for downgrading" in lowered
    assert PROPOSED_HEADING.lstrip("# ").lower() in lowered
