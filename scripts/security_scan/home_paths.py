"""Show the home directory as `~` everywhere in stored scan data, identities included.

Python 3.9 compatible (see config.py). Pure.

Applied once to every collector section before the snapshot is written, so ids,
facts, info, violations, notes, and errors are all portable and carry no account name.
Only the home path itself, or the home path followed by `/`, a quote, whitespace, or a
separator is rewritten: `/Users/example2` is a different account and is left alone.
"""

import re
from pathlib import Path
from typing import Any

PATH_BOUNDARY = r"(?=$|[/\s'\":;,)\]}])"


def home_pattern(home: Path) -> "re.Pattern":
    """Regex matching the home path at a path boundary."""
    return re.compile(re.escape(str(home).rstrip("/")) + PATH_BOUNDARY)


def tildify_value(value: Any, home: Path) -> Any:
    """Deep copy of a JSON-like value with the home path replaced by `~` in every string (keys too)."""
    pattern = home_pattern(home)

    def convert(node: Any) -> Any:
        if isinstance(node, str):
            return pattern.sub("~", node)
        if isinstance(node, dict):
            return {convert(key): convert(child) for key, child in node.items()}
        if isinstance(node, (list, tuple)):
            return [convert(child) for child in node]
        return node

    return convert(value)
