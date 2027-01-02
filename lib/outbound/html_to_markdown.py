"""Telegram-style HTML to Markdown, for a surface that renders Markdown.

Knows the tags Telegram accepts (b, i, u, s, code, pre, a, blockquote, tg-spoiler and their
aliases). Any other tag is dropped and its text kept, so no raw tag ever shows.

How: the HTML becomes a flat list of styled runs, and each run is written with its own markers,
one line at a time (Markdown emphasis cannot cross a blank line).
Python 3.9, stdlib only.
"""

import re
import unicodedata
from html.parser import HTMLParser
from typing import FrozenSet, List, NamedTuple, Optional, Tuple

from lib.outbound.markdown_text import escape_inline, escape_inline_piece, escape_line_start

STYLE_OF_TAG = {
    "b": "bold",
    "strong": "bold",
    "i": "italic",
    "em": "italic",
    "s": "strike",
    "strike": "strike",
    "del": "strike",
    "code": "code",
    "pre": "pre",
    "blockquote": "quote",
}
BLOCK_STYLES = frozenset({"pre", "quote"})
MARKER_OF_STYLE = (("bold", "**"), ("italic", "*"), ("strike", "~~"))
LINKABLE_URL = re.compile(r"(?:https?://|mailto:)", re.IGNORECASE)
URL_ESCAPES = {
    "(": "%28",
    ")": "%29",
    "<": "%3C",
    ">": "%3E",
    " ": "%20",
    "\\": "%5C",
    "\n": "",
}
ZERO_WIDTH_SPACE = "\u200b"


class Run(NamedTuple):
    """Consecutive text with one set of styles and at most one link."""

    text: str
    styles: FrozenSet[str]
    link: Optional[str]


class RunCollector(HTMLParser):
    """Parses HTML into `runs`. Unbalanced or unknown tags are tolerated."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.runs: List[Run] = []
        self.open_tags: List[Tuple[str, Optional[str]]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "br":
            self.handle_data("\n")
        elif tag in STYLE_OF_TAG or tag == "a":
            self.open_tags.append((tag, dict(attrs).get("href")))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.open_tags) - 1, -1, -1):
            if self.open_tags[index][0] == tag:
                del self.open_tags[index]
                return

    def handle_data(self, data: str) -> None:
        styles = frozenset(STYLE_OF_TAG[tag] for tag, _ in self.open_tags if tag in STYLE_OF_TAG)
        link = next((href for tag, href in reversed(self.open_tags) if tag == "a" and href), None)
        if self.runs and self.runs[-1].styles == styles and self.runs[-1].link == link:
            self.runs[-1] = self.runs[-1]._replace(text=self.runs[-1].text + data)
        else:
            self.runs.append(Run(data, styles, link))


def is_punctuation(character: str) -> bool:
    return unicodedata.category(character)[0] in "PS"


def is_word_like(character: str) -> bool:
    """Anything the renderer may treat as a letter beside a marker. It reads emoji by halves, so they count."""
    return bool(character) and not character.isspace() and (ord(character) > 0xFFFF or not is_punctuation(character))


def markers_of(run: Run) -> str:
    return "".join(marker for style, marker in MARKER_OF_STYLE if style in run.styles)


def backtick_fence(text: str, minimum: int) -> str:
    """Backticks one longer than the longest run inside `text`."""
    longest = max((len(ticks) for ticks in re.findall(r"`+", text)), default=0)
    return "`" * max(minimum, longest + 1)


def code_span(text: str) -> str:
    fence = backtick_fence(text, 1)
    padding = " " if text.startswith("`") or text.endswith("`") else ""
    return fence + padding + text + padding + fence


def render_segment(text: str, run: Run, before: str, after: str) -> Tuple[str, bool]:
    """One run's text within one line, and whether it ends in live markup.

    `before`/`after` are its neighbor characters.
    """
    core = text.strip()
    if not core:
        return text, False
    lead, tail = text[:len(text) - len(text.lstrip())], text[len(text.rstrip()):]
    is_link, is_code = bool(run.link and LINKABLE_URL.match(run.link)), "code" in run.styles
    markers = markers_of(run)
    if is_code:
        written = code_span(core)
    elif is_link:
        written = escape_inline_piece(core)   # a URL inside a link's label is not linked again
    else:
        written = escape_inline(core, markup_follows=bool(markers or (after.strip() and not tail)))
    if is_link:
        target = "".join(URL_ESCAPES.get(character, character) for character in run.link)
        written = f"[{written}]({target})"
    # CommonMark ignores a marker squeezed between a word and punctuation: better no style than stray `**`.
    edge_start, edge_end = written[0], written[-1]
    blocked = ((is_word_like(before) and not lead and is_punctuation(edge_start))
               or (is_word_like(after) and not tail and is_punctuation(edge_end)))
    if is_code and re.search(r"[*~`]", core):
        blocked = True   # the renderer can pair a marker outside the code with one inside it
    marked = bool(markers) and not blocked
    if marked:
        written = markers + written + markers[::-1]
    return lead + written + tail, (marked or is_code) and not tail


class MarkdownWriter:
    """Joins rendered runs into lines, adding quote prefixes and block separation."""

    def __init__(self) -> None:
        self.lines: List[str] = [""]
        self.fresh_line = True   # nothing but the quote prefix is on the current line
        self.ends_in_markup = False

    def new_line(self, quoted: bool) -> None:
        self.lines.append("> " if quoted else "")
        self.fresh_line = True

    def close_block(self) -> None:
        """A blank line, so what follows is not absorbed into the quote before it."""
        if self.lines[-1] != "":
            self.lines.append("")
        self.lines.append("")
        self.fresh_line = True

    def write(self, text: str, ends_in_markup: bool) -> None:
        if not text:
            return
        if self.fresh_line:
            text = escape_line_start(text) if not text.startswith(("**", "`", "[", "~~", "*")) else text
        elif self.ends_in_markup and text[0] == self.lines[-1][-1]:
            text = ZERO_WIDTH_SPACE + text   # `**a**` then `*b*` would read as one run of stars
        self.lines[-1] += text
        self.fresh_line, self.ends_in_markup = False, ends_in_markup


def write_preformatted(writer: MarkdownWriter, run: Run) -> None:
    fence = backtick_fence(run.text, 3)
    quoted = "quote" in run.styles
    if not writer.fresh_line:
        writer.new_line(quoted)
    prefix = "> " if quoted else ""
    writer.lines[-1] = prefix + fence
    writer.lines.extend(prefix + line for line in run.text.strip("\n").split("\n"))
    writer.lines.append(prefix + fence)
    writer.new_line(False)


def neighbor_character(runs: List[Run], index: int, position: int) -> str:
    """The character a run touches in its neighbor; "" at the ends or beside a line break."""
    if not 0 <= index < len(runs) or not runs[index].text:
        return ""
    character = runs[index].text[position]
    # Two styled runs may get a zero-width space between their markers, which counts as a letter.
    return ZERO_WIDTH_SPACE if markers_of(runs[index]) and not character.isspace() else character


def html_to_markdown(source_html: str) -> str:
    """Markdown that renders like `source_html`; text that looks like Markdown stays literal."""
    collector = RunCollector()
    collector.feed(source_html)
    collector.close()
    writer, runs, was_quoted = MarkdownWriter(), collector.runs, False
    for index, run in enumerate(runs):
        quoted = "quote" in run.styles
        if was_quoted and not quoted:
            writer.close_block()
            run = run._replace(text=run.text.lstrip("\n"))
        elif quoted and not was_quoted:
            if not writer.fresh_line:
                writer.new_line(False)
            writer.lines[-1] = "> "
        was_quoted = quoted
        if "pre" in run.styles:
            write_preformatted(writer, run)
            if index + 1 < len(runs) and runs[index + 1].text.startswith("\n"):
                runs[index + 1] = runs[index + 1]._replace(text=runs[index + 1].text[1:])
            continue
        before, after = neighbor_character(runs, index - 1, -1), neighbor_character(runs, index + 1, 0)
        segments = run.text.split("\n")
        for position, segment in enumerate(segments):
            if position:
                writer.new_line(quoted)
            writer.write(*render_segment(segment, run, before if position == 0 else "",
                                         after if position == len(segments) - 1 else ""))
    return "\n".join(line.rstrip(" ") for line in writer.lines).strip("\n")
