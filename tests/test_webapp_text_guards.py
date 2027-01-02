"""Two client guards, under node: Markdown that would freeze the parser shows as plain text
(`renderMarkdownSafe` in api.js), and a sensitive message's text never enters the on-device cache
(chat_cache.js).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
STATIC = TESTS.parent / "app" / "static"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

FREEZING = ["links_never_closed", "links_then_parens", "links_on_many_lines", "angle_links", "emphasis_never_closed",
            "hostile_markup"]


def run_harness(name, folder):
    completed = subprocess.run([NODE, str(TESTS / "js" / name), str(folder)], capture_output=True, text=True,
                               timeout=60, check=False)
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


@pytest.fixture(scope="module")
def rendered():
    return run_harness("markdown_guard_harness.js", STATIC)


@pytest.mark.parametrize("name", FREEZING)
def test_text_that_would_freeze_the_parser_shows_as_plain_text(rendered, name):
    assert rendered[name]["ms"] < 500 and not rendered[name]["parsed"]


def test_the_plain_fallback_is_escaped(rendered):
    assert rendered["hostile_markup"]["head"].startswith("<p>&lt;img src=x onerror=y&gt;<br>")


@pytest.mark.parametrize("name", ["many_links", "many_bullets", "bold_table"])
def test_ordinary_long_markdown_is_still_parsed(rendered, name):
    assert rendered[name]["parsed"]


def test_the_guard_itself_is_fast(rendered):
    assert rendered["long_run_without_links"]["ms"] < 500


def test_a_sensitive_text_is_not_stored_on_the_device():
    result = run_harness("chat_cache_harness.js", STATIC / "js")
    plain, secret, photo = result["stored"]
    assert plain["body"] == "plain words"
    assert "TOKTOK" not in json.dumps(result["stored"]) and "not kept on this device" in secret["body"]
    assert (secret["seq"], secret["meta"]["sensitive"]) == (2, True)
    assert "body" not in photo
    assert result["original"] == "link #TOKTOK"   # the live row still shows the link
