"""The jump-to-latest chevron must float over the message list, never take layout space.

If any stylesheet gives `.chat-jump` an in-flow position, the list narrows while the
button shows, and hiding it on tap resizes the list, so the viewport's keep-position
ResizeObserver cancels the smooth scroll: the button vanishes and nothing moves
(seen in the iOS 27 Simulator and Playwright WebKit, Dec 25 2026).
"""
import re
from pathlib import Path

CSS_DIR = Path(__file__).resolve().parents[1] / "app" / "static" / "css"
RULE_PATTERN = re.compile(r"([^{}]+)\{([^{}]*)\}")
FLOATING_POSITIONS = {"absolute", "fixed"}


def position_values_for_selector(css_text: str, selector: str) -> list[str]:
    """Return every `position` value declared by rules whose selector list contains `selector` exactly."""
    css_without_comments = re.sub(r"/\*.*?\*/", "", css_text, flags=re.DOTALL)
    values = []
    for selector_list, body in RULE_PATTERN.findall(css_without_comments):
        selectors = [part.strip() for part in selector_list.split(",")]
        if selector not in selectors:
            continue
        values += re.findall(r"(?:^|;)\s*position:\s*([a-z-]+)", body)
    return values


def test_chat_jump_button_is_never_given_an_in_flow_position():
    offending = {}
    for css_path in sorted(CSS_DIR.glob("*.css")):
        values = position_values_for_selector(css_path.read_text(), ".chat-jump")
        bad = [value for value in values if value not in FLOATING_POSITIONS]
        if bad:
            offending[css_path.name] = bad
    assert not offending, offending
