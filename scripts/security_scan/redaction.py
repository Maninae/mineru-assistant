"""The one redaction function for every command line, argument list, URL, and env value the scan stores.

Python 3.9 compatible (see config.py). Pure.

What is replaced with `<redacted>` (when in doubt, redact):
  - URLs: userinfo, the whole query string and fragment, and any path segment that looks like a credential
  - `Authorization:` headers, `Bearer`/`Basic` credentials
  - the value after a flag or key whose name contains key/token/secret/password/passwd/auth/
    bearer/credential/cookie/session, in `--flag value`, `--flag=value`, `KEY=value`, and `"key": "value"` forms
  - standalone token-like strings: known key prefixes (sk-, ghp_, github_pat_, xox?-, AKIA, AIza, glpat-, ...),
    JWT-shaped strings, long hex, and long high-entropy strings mixing letters and digits
Callers store the redacted text for humans plus `sha256` of the UNREDACTED value
(redact_with_digest), so a rotated secret is still a detected change without being stored.
"""

import hashlib
import math
import re
from collections import Counter
from typing import List, Tuple
from urllib.parse import urlsplit, urlunsplit

REDACTED = "<redacted>"
DIGEST_HEX_CHARS = 16
SECRET_WORDS = r"(?:key|token|secret|password|passwd|pwd|auth|bearer|credential|cookie|session|apikey)"
SECRET_FLAG_ONLY = re.compile(r"(?i)^--?[\w.-]*" + SECRET_WORDS + r"[\w.-]*$")
URL_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>`]+")
AUTHORIZATION_HEADER = re.compile(r"(?i)(authorization\s*[:=]\s*)(?:(bearer|basic|token|digest)\s+)?[^\s'\"]+")
BEARER_OR_BASIC = re.compile(r"(?i)\b(bearer|basic)\s+(?!<redacted>)[A-Za-z0-9._~+/=-]{6,}")
QUOTED_KEY_VALUE = re.compile(r"(?i)([\"']?[\w.-]*" + SECRET_WORDS + r"[\w.-]*[\"']?\s*:\s*[\"'])([^\"']+)([\"'])")
FLAG_VALUE = re.compile(r"(?i)(--?[\w.-]*" + SECRET_WORDS + r"[\w.-]*)(=|\s+)([\"']?)(?!-)([^\s\"']+)")
KEY_EQUALS_VALUE = re.compile(r"(?i)\b([A-Za-z_][\w.-]*" + SECRET_WORDS + r"[\w.-]*)=([\"']?)([^\s\"'&;]+)")
KNOWN_PREFIX_TOKEN = re.compile(
    r"\b(?:sk-|sk_live_|sk_test_|rk_live_|ghp_|gho_|ghs_|ghu_|ghr_|github_pat_|xox[abposr]-|AKIA|ASIA|AIza|"
    r"glpat-|hf_|npm_|pypi-|SG\.)[A-Za-z0-9_\-.]{8,}")
JWT_LIKE = re.compile(r"\beyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]{5,}")
LONG_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")
ENTROPY_CANDIDATE = re.compile(r"[A-Za-z0-9_+=-]{24,}")
MIN_TOKEN_ENTROPY_BITS = 3.5
MIN_PATH_SEGMENT_TOKEN_CHARS = 16


def shannon_entropy(text: str) -> float:
    """Bits per character of the string's own character distribution."""
    counts = Counter(text)
    return -sum((count / len(text)) * math.log2(count / len(text)) for count in counts.values())


def looks_like_token(text: str, min_chars: int = 24) -> bool:
    """Known key prefix, JWT/hex shape, or a long high-entropy run mixing letters and digits."""
    if KNOWN_PREFIX_TOKEN.search(text) or JWT_LIKE.search(text) or LONG_HEX.fullmatch(text):
        return True
    if len(text) < min_chars or not re.fullmatch(r"[A-Za-z0-9_+=.~-]+", text):
        return False
    has_letter = any(character.isalpha() for character in text)
    has_digit = any(character.isdigit() for character in text)
    return has_letter and has_digit and shannon_entropy(text) >= MIN_TOKEN_ENTROPY_BITS


def redact_url(url: str) -> str:
    """URL with userinfo, query, fragment, and credential-looking path segments replaced."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED
    host = parts.netloc.rsplit("@", 1)[-1]
    netloc = "%s@%s" % (REDACTED, host) if "@" in parts.netloc else parts.netloc
    segments = [REDACTED if looks_like_token(segment, MIN_PATH_SEGMENT_TOKEN_CHARS) else segment
                for segment in parts.path.split("/")]
    return urlunsplit((parts.scheme, netloc, "/".join(segments), REDACTED if parts.query else "",
                       REDACTED if parts.fragment else ""))


def redact_standalone_tokens(text: str) -> str:
    """Replace prefix-keyed, JWT, hex, and high-entropy token-like runs."""
    text = KNOWN_PREFIX_TOKEN.sub(REDACTED, text)
    text = JWT_LIKE.sub(REDACTED, text)
    text = LONG_HEX.sub(REDACTED, text)
    return ENTROPY_CANDIDATE.sub(lambda match: REDACTED if looks_like_token(match.group(0)) else match.group(0), text)


def redact_text(text: str) -> str:
    """Redacted copy of one command line, URL, or value (idempotent)."""
    redacted = URL_PATTERN.sub(lambda match: redact_url(match.group(0)), str(text))
    redacted = AUTHORIZATION_HEADER.sub(
        lambda match: match.group(1) + ((match.group(2) + " ") if match.group(2) else "") + REDACTED, redacted)
    redacted = BEARER_OR_BASIC.sub(lambda match: match.group(1) + " " + REDACTED, redacted)
    redacted = QUOTED_KEY_VALUE.sub(lambda match: match.group(1) + REDACTED + match.group(3), redacted)
    redacted = FLAG_VALUE.sub(lambda match: match.group(1) + match.group(2) + match.group(3) + REDACTED, redacted)
    redacted = KEY_EQUALS_VALUE.sub(lambda match: match.group(1) + "=" + match.group(2) + REDACTED, redacted)
    return redact_standalone_tokens(redacted)


def value_digest(text: str) -> str:
    """sha256 prefix of the UNREDACTED value (detects changes without storing the value)."""
    return hashlib.sha256(str(text).encode("utf-8", errors="replace")).hexdigest()[:DIGEST_HEX_CHARS]


def redact_with_digest(text: str) -> Tuple[str, str]:
    """(redacted text for humans, digest of the original for comparison)."""
    return redact_text(text), value_digest(text)


def redact_argv(arguments: List[str]) -> List[str]:
    """Redact an argument list; a bare secret-named flag (`--api-key`) redacts the NEXT argument too."""
    redacted = []  # type: List[str]
    redact_next = False
    for argument in arguments:
        text = str(argument)
        if redact_next and not text.startswith("-"):
            redacted.append(REDACTED)
            redact_next = False
            continue
        redact_next = bool(SECRET_FLAG_ONLY.match(text))
        redacted.append(redact_text(text))
    return redacted
