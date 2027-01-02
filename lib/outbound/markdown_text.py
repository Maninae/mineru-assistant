"""Make text safe to show in a Markdown renderer: literal text, and Markdown that quotes raw tags.

The web chat renders GitHub-flavored Markdown with line breaks kept. Two needs:
  - `escape_markdown`: text that must appear exactly as written (a plain message, text inside HTML).
  - `escape_raw_html_tags`: Markdown from a script, where `<name>` is words, as Telegram shows it.
    The renderer would take it for a tag and drop it.

Escapes are plain CommonMark backslashes, so a preview can undo them with one rule (`\\X` -> `X`).
Python 3.9, stdlib only.
"""

import re

NO_BREAK_SPACE = "\u00a0"
# A bare URL stays untouched: a backslash inside it would end up in the link.
BARE_URL_PATTERN = re.compile(r"https?://[^\s<>\"`\\]+")
URL_TRAILING_PUNCTUATION = ".,:;!?*_~|[]'"
ALWAYS_SPECIAL = re.compile(r"([\\`*\[\]<~|])")
# `_` only formats at a word edge, and escaping it inside file_names would be noise.
EDGE_UNDERSCORE = re.compile(r"(?<![^\W_])_|_(?![^\W_])")
ENTITY_START = re.compile(r"&(?=#?\w+;)")
LINE_START_MARK = re.compile(r"^(\s*)([#>+=-])")
LINE_START_NUMBER = re.compile(r"^(\s*\d{1,9})([.)])(?=\s|$)")
LINE_START_SPACES = re.compile(r"^[ \t]+")

CODE_PATTERN = re.compile(r"(```[\s\S]*?(?:```|\Z)|`[^`\n]+`)")
RAW_TAG_START = re.compile(r"(?<!\\)<(?=[A-Za-z/!?])(?!(?:https?://|mailto:)[^\s<>]*>)")


def escape_inline(text: str, markup_follows: bool = False) -> str:
    """Escape what could format inside a line. URLs are left alone.

    The renderer links a bare URL up to the next space, escapes and markers included, so a URL
    with either right behind it (`markup_follows`: right after the whole text) is written `<url>`.
    """
    pieces, position = [], 0
    for match in BARE_URL_PATTERN.finditer(text):
        url = match.group(0).rstrip(URL_TRAILING_PUNCTUATION)
        end = match.start() + len(url)
        glued = re.match(r"\S*", text[end:]).group(0)
        needs_brackets = ("\\" in escape_inline_piece(glued) or ALWAYS_SPECIAL.search(url)
                          or (markup_follows and end + len(glued) == len(text)))
        pieces += [escape_inline_piece(text[position:match.start()]),
                   f"<{url}>" if needs_brackets else url]
        position = end
    return "".join(pieces) + escape_inline_piece(text[position:])


def escape_inline_piece(text: str) -> str:
    text = ALWAYS_SPECIAL.sub(r"\\\1", text)
    text = EDGE_UNDERSCORE.sub(r"\\_", text)
    return ENTITY_START.sub(r"\\&", text)


def escape_line_start(line: str) -> str:
    """Stop a line from opening a heading, quote, list, rule or indented code block."""
    line = LINE_START_MARK.sub(r"\1\\\2", line)
    line = LINE_START_NUMBER.sub(r"\1\\\2", line)
    return LINE_START_SPACES.sub(lambda spaces: NO_BREAK_SPACE * len(spaces.group(0).expandtabs(4)), line)


def escape_markdown(text: str) -> str:
    """Markdown that renders as exactly `text`."""
    return "\n".join(escape_line_start(escape_inline(line)) for line in text.splitlines())


def escape_raw_html_tags(markdown: str) -> str:
    """The same Markdown with `<tag>` outside code shown as words instead of parsed as HTML."""
    return "".join(piece if index % 2 else RAW_TAG_START.sub(r"\\<", piece)
                   for index, piece in enumerate(CODE_PATTERN.split(markdown)))
