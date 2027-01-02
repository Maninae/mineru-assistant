"""Workspace paths and images in assistant chat bubbles (app/static/js/chat_links.js).

Guards the link rules (only served roots, never `..` / hidden / unknown extensions,
brief paths only for real feed dirs) under node, and the static safety contract:
no innerHTML, images only from /raw/library, Back returns to the chat.
"""
import json
import shutil
import subprocess
import time
import unittest
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent.parent / "app" / "static"
HARNESS = Path(__file__).resolve().parent / "js" / "chat_links_harness.js"
NODE = shutil.which("node")


def read(relative_path: str) -> str:
    """Return the text of a shipped static file."""
    return (STATIC_DIR / relative_path).read_text()


def linked_paths(*texts: str) -> list:
    """Run the harness over texts; each result is a list of [text, kind, source|feed, relpath|filename]."""
    completed = subprocess.run([NODE, str(HARNESS), str(STATIC_DIR / "js"), json.dumps(list(texts))],
                               capture_output=True, text=True, timeout=60, check=False)
    if completed.returncode != 0:
        raise AssertionError(completed.stderr)
    return json.loads(completed.stdout.strip().splitlines()[-1])


@unittest.skipIf(NODE is None, "node is not installed")
class ChatPathRuleTests(unittest.TestCase):
    """The pure path scan, with feed dirs briefs_morning -> morning and briefs_news -> news."""

    def test_library_and_brief_paths_link_with_trailing_punctuation_trimmed(self):
        result = linked_paths("see reports/a.md.", "(briefs_news/briefs/x.md)", "`briefs_morning/m.md`")
        self.assertEqual(result[0], [["reports/a.md", "library", "reports", "a.md"]])
        self.assertEqual(result[1], [["briefs_news/briefs/x.md", "brief", "news", "briefs/x.md"]])
        self.assertEqual(result[2], [["briefs_morning/m.md", "brief", "morning", "m.md"]])

    def test_workspace_prefixes_are_accepted(self):
        result = linked_paths("~/.mineru/reports/b.pdf and /Users/me/.mineru/creations/c.html")
        self.assertEqual(result[0], [["~/.mineru/reports/b.pdf", "library", "reports", "b.pdf"],
                                     ["/Users/me/.mineru/creations/c.html", "library", "creations", "c.html"]])

    def test_unserved_roots_stay_plain(self):
        self.assertEqual(linked_paths(
            "memory/daily/a.md outbox/a.md briefs_coral/a.md ~/scratch/a.png cache/x.json",
            "/Users/me/Developer/x/reports/a.md",
            "~/.mineru/memory/daily/a.md",
        ), [[], [], []])

    def test_traversal_hidden_empty_and_unknown_extensions_stay_plain(self):
        self.assertEqual(linked_paths(
            "reports/a/../../memory/x.md", "reports/.hidden.md", "reports/sub/.git/config.md",
            "reports/x.exe", "reports/x.svg", "reports/a//b.md", "briefs_morning/x.json",
        ), [[], [], [], [], [], [], []])

    def test_segments_with_spaces_or_url_syntax_stay_plain(self):
        # The server strips leading whitespace, so `reports/ .x.png` would otherwise reach a dotfile.
        self.assertEqual(linked_paths(
            "IMG:reports/ .secret.png", "IMG:reports/\u00a0.secret.png", "IMG:reports/\u3000.dir/a.png",
            "IMG:reports/a%2e.png", "IMG:reports/a?.png", "IMG:reports/a#b.png", "IMG:reports\\a.png",
        ), [[], [], [], [], [], [], []])

    def test_workspace_prefix_is_bounded(self):
        self.assertEqual(linked_paths("/Users/" + "u" * 65 + "/.mineru/reports/a.md")[0], [])

    def test_hostile_punctuation_run_scans_in_linear_time(self):
        # Unbounded repeats made this take ~3.7 s in node (and freeze WebKit for longer).
        hostile = "reports/a" + ")" * 100000 + "a " + "reports/b" + "." * 100000 + "b"
        started = time.monotonic()
        linked_paths(hostile)
        self.assertLess(time.monotonic() - started, 1.5)

    def test_image_sources_resolve_only_under_library_roots(self):
        result = linked_paths("IMG:reports/figs/c.png", "IMG:https://x/y.png", "IMG:../reports/a.png",
                              "IMG:~/.mineru/creations/z.webp")
        self.assertEqual(result[0], [["reports/figs/c.png", "library", "reports", "figs/c.png"]])
        self.assertEqual(result[1], [])
        self.assertEqual(result[2], [])
        self.assertEqual(result[3], [["~/.mineru/creations/z.webp", "library", "creations", "z.webp"]])


class ChatLinksStaticContractTests(unittest.TestCase):
    """Static guards on chat_links.js and its wiring."""

    def test_no_markup_is_built_from_strings(self):
        links_js = read("js/chat_links.js")
        self.assertNotIn("innerHTML", links_js)
        self.assertNotIn("insertAdjacentHTML", links_js)
        self.assertNotIn("outerHTML", links_js)

    def test_inline_images_load_only_from_the_raw_library_route(self):
        links_js = read("js/chat_links.js")
        src_writes = [line for line in links_js.splitlines() if "setAttribute('src'" in line]
        self.assertEqual(len(src_writes), 1)
        self.assertIn("'/raw/library/' + encodeURIComponent(target.source)", src_writes[0])
        self.assertIn("LIBRARY_ROOTS = ['reports', 'creations']", links_js)

    def test_brief_links_push_so_back_returns_to_the_chat(self):
        links_js = read("js/chat_links.js")
        self.assertIn("MineruRouter.navigate({ view: 'brief'", links_js)
        self.assertIn("openBriefFromExternal(target.feedId, target.filename, null, { fromHistory: true })", links_js)

    def test_bubbles_are_decorated_after_sanitizing(self):
        render_js = read("js/chat_render.js")
        build = render_js.split("function buildMarkdownBubble", 1)[1]
        self.assertLess(build.index("renderMarkdownSafe"), build.index("decorateWorkspaceContent"))
        index_html = read("index.html")
        self.assertLess(index_html.index("/static/js/chat_links.js"), index_html.index("/static/js/chat_render.js"))
        self.assertLess(index_html.index("/static/js/api.js"), index_html.index("/static/js/chat_links.js"))


if __name__ == "__main__":
    unittest.main()
