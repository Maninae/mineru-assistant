"""Plain and HTML input survive the trip through the web chat's own Markdown renderer (marked).

The rendered checks need `node` and skip without it.
"""

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from lib.outbound.html_to_markdown import html_to_markdown
from lib.outbound.markdown_text import escape_markdown, escape_raw_html_tags

MARKED = Path(__file__).resolve().parent.parent / "app" / "static" / "vendor" / "marked.min.js"
RENDER_SCRIPT = """
const loaded = require(process.argv[1]); const marked = loaded.marked || loaded;
const inputs = JSON.parse(require('fs').readFileSync(0, 'utf8'));
console.log(JSON.stringify(inputs.map((text) => marked.parse(text, { breaks: true, gfm: true }))));
"""
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


def render(markdown: str) -> str:
    done = subprocess.run(["node", "-e", RENDER_SCRIPT, str(MARKED)], input=json.dumps([markdown]),
                          capture_output=True, text=True, timeout=30, check=True)
    return json.loads(done.stdout)[0]


def visible_text(rendered: str) -> str:
    spaced = re.sub(r"<br>|</p>", " ", rendered.replace("\n", " "))
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", spaced)).split())


PLAIN_TEXTS = [
    "**bold** <b>x</b> & [a](b) `c` ~~d~~ _e_ snake_case_name",
    "# not a heading\n- not a list\n1. nor this\n2) or this\n> nor a quote\n+ plus\n=== \n---",
    "    indented\n\ttabbed",
    "a | b\n--|--\n1 | 2",
    "&lt;b&gt; &amp; &copy; AT&T",
    "back\\slash \\* C:\\dir\\",
    "![img](https://example.com/x.png) ```\nfence\n```",
    "<script>alert(1)</script> <!-- c -->",
]


@needs_node
@pytest.mark.parametrize("text", PLAIN_TEXTS)
def test_plain_text_renders_literally(text):
    rendered = render(escape_markdown(text))
    assert visible_text(rendered) == " ".join(text.split())
    assert set(re.findall(r"<(\w+)", rendered)) <= {"p", "br", "a"}
    assert "<img" not in rendered


@needs_node
def test_a_plain_link_cannot_hide_its_target():
    rendered = render(escape_markdown("[Full brief](https://evil.example/x)"))
    assert "[Full brief](" in visible_text(rendered) and ">Full brief<" not in rendered


@needs_node
@pytest.mark.parametrize("source_html,expected", [
    ("<b>Done</b> in <i>3 min</i>", "<p><strong>Done</strong> in <em>3 min</em></p>"),
    ("<b>Title </b>next", "<p><strong>Title</strong> next</p>"),
    ("<b>one\ntwo</b>", "<p><strong>one</strong><br><strong>two</strong></p>"),
    ("<b>a\n\nb</b>", "<p><strong>a</strong></p>\n<p><strong>b</strong></p>"),
    ("<b><i>x</i></b>", "<p><em><strong>x</strong></em></p>"),
    ("<s>old</s> <u>kept</u> <tg-spoiler>s</tg-spoiler>", "<p><del>old</del> kept s</p>"),
    ("<code>a_b*c*</code>", "<p><code>a_b*c*</code></p>"),
    ("a*b_ &lt;tag&gt; &amp;amp;", "<p>a*b_ &lt;tag&gt; &amp;amp;</p>"),
    ('<a href="https://x.example/a_(b)?c=1&amp;d=2">log <b>1</b></a>',
     '<p><a href="https://x.example/a_%28b%29?c=1&d=2">log</a> '
     '<strong><a href="https://x.example/a_%28b%29?c=1&d=2">1</a></strong></p>'),
    ('<a href="javascript:alert(1)">x</a>', "<p>x</p>"),
    ("<blockquote>q1\nq2</blockquote>after", "<blockquote>\n<p>q1<br>q2</p>\n</blockquote>\n<p>after</p>"),
    ("<unknown a='<b>'>kept</unknown>", "<p>kept</p>"),
    ("- a\n- b", "<p>- a<br>- b</p>"),
])
def test_html_renders_the_same(source_html, expected):
    assert render(html_to_markdown(source_html)).strip() == expected


@needs_node
def test_preformatted_block_between_text():
    rendered = render(html_to_markdown('log:<pre><code class="language-py">if a &lt; b:\n  ```x```</code></pre>\ndone'))
    assert rendered.strip() == "<p>log:</p>\n<pre><code>if a &lt; b:\n  ```x```\n</code></pre>\n<p>done</p>"


@needs_node
def test_markdown_shows_raw_tags_as_words_but_leaves_code_and_autolinks():
    source = "Use <name> and `<b>`\n\n```\n<job>\n```\n<https://example.com>"
    rendered = render(escape_raw_html_tags(source))
    assert "Use &lt;name&gt;" in rendered and "<code>&lt;b&gt;</code>" in rendered
    assert "<code>&lt;job&gt;" in rendered and '<a href="https://example.com">' in rendered


def test_squeezed_markers_are_dropped_rather_than_shown():
    assert html_to_markdown("x<b>(y)</b>z") == "x(y)z"


@pytest.mark.parametrize("broken", ["<b>open", "</b>close", "<", "a < b", "<a href=", "<b><i>x</b></i>", "", "&#0;"])
def test_broken_html_never_raises(broken):
    assert isinstance(html_to_markdown(broken), str)
