"""iOS Safari zooms the page when a text field under 16px gets focus; the phone-facing fields must stay at 16px or more.

On the lock page the zoom enlarged the card and pushed it off the right edge behind the
keyboard (seen in the iOS 27 Simulator, Dec 25 2026).
"""
import re
from pathlib import Path

CSS_DIR = Path(__file__).resolve().parents[1] / "app" / "static" / "css"
IOS_FOCUS_ZOOM_THRESHOLD_PX = 16
PHONE_TEXT_FIELD_RULES = [
    ("lock.css", ".lock-input"),
    ("chat.css", ".chat-input"),
]


def font_size_px_of_rule(css_text: str, selector: str) -> int:
    """Return the font-size (px) declared in the first rule whose selector list is exactly `selector`."""
    pattern = re.compile(r"(?:^|\})\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", re.MULTILINE)
    match = pattern.search(css_text)
    assert match, f"rule {selector} not found"
    size = re.search(r"font-size:\s*(\d+)px", match.group(1))
    assert size, f"{selector} declares no px font-size"
    return int(size.group(1))


def test_phone_text_fields_are_at_least_16px_so_ios_does_not_zoom_on_focus():
    for css_name, selector in PHONE_TEXT_FIELD_RULES:
        css_text = (CSS_DIR / css_name).read_text()
        assert font_size_px_of_rule(css_text, selector) >= IOS_FOCUS_ZOOM_THRESHOLD_PX, (css_name, selector)
