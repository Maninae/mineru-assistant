"""The one redaction function for every command line, argument list, URL, and env value the scan stores.

Python 3.9 compatible (see config.py). Pure.

What is replaced with `<redacted>`, at ANY length (when in doubt, redact):
  - nested shell text (`sh -c '...'`, `bash -c "..."`, here-strings `<<< '...'`): the same rules,
    applied recursively to the inner text
  - URLs: userinfo, the whole query string and fragment, credential-looking path segments, and the
    whole path of known webhook hosts (Slack, Discord, Teams)
  - header-style `Name: value` where the name is Authorization, Proxy-Authorization, Cookie,
    X-Api-Key, or contains a secret word; `Bearer`/`Basic` credentials
  - `"key": "value"` JSON pairs, `--flag value` / `--flag=value`, and `NAME=value` (also as a
    leading `NAME=value cmd`) whenever the key/flag/name contains a secret word:
    key, token, secret, pass, pwd, auth, bearer, credential, cookie, session
  - `-u` / `--user` values; `-p` values of database and login clients (mysql, sshpass, mongo, ...);
    `redis-cli -a` values
  - standalone token-like strings: known key prefixes (sk-, ghp_, github_pat_, xox?-, AKIA, AIza,
    glpat-, ...), JWT-shaped and base64-JSON (`eyJ...`) strings, AWS-style 40-character secrets,
    long hex, and long high-entropy strings mixing letters and digits
Callers store the redacted text plus `value_digest` of the UNREDACTED value, so a rotated secret
is still a detected change without being stored.
"""

import hashlib
import math
import os
import re
from collections import Counter
from typing import List, Tuple
from urllib.parse import urlsplit, urlunsplit

REDACTED = "<redacted>"
DIGEST_HEX_CHARS = 16
MAX_NESTING = 3
SECRET_WORDS = r"(?:key|token|secret|pass|pwd|auth|bearer|credential|cookie|session)"
# A name (identifier-like) that contains a secret word anywhere, e.g. TOKEN, DB_PASS, x-api-key.
SECRET_NAME = r"(?=[\w.-]*" + SECRET_WORDS + r")[A-Za-z_][\w.-]*"
SECRET_FLAG_ONLY = re.compile(r"(?i)^--?" + SECRET_NAME + r"$")
NESTED_SHELL_TEXT = re.compile(r"(-c|<<<)(\s*)(['\"])(.*?)(\3)", re.DOTALL)
URL_PATTERN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>`]+")
HEADER_NAME = r"(?:proxy-authorization|authorization|set-cookie|cookie|x-api-key|" + SECRET_NAME + r")"
HEADER_VALUE = re.compile(r"(?i)(?<![\w.-])(" + HEADER_NAME + r")(\s*:\s*)((?:(?:bearer|basic|token|digest)\s+)?)(?!<redacted>)([^\s\"']+)")
BEARER_OR_BASIC = re.compile(r"(?i)\b(bearer|basic)\s+(?!<redacted>)[A-Za-z0-9._~+/=:-]{4,}")
QUOTED_KEY_VALUE = re.compile(r"(?i)([\"']" + SECRET_NAME + r"[\"']\s*:\s*[\"'])([^\"']+)([\"'])")
FLAG_VALUE = re.compile(r"(?i)(?<![\w-])(--?" + SECRET_NAME + r")(=|\s+)([\"']?)(?!-)(?!<redacted>)([^\s\"']+)")
KEY_EQUALS_VALUE = re.compile(r"(?i)(?<![\w.-])(" + SECRET_NAME + r")=([\"']?)(?!<redacted>)([^\s\"'&;]+)")
USER_OPTION = re.compile(r"(?<![\w-])(-u|--user)(=|\s+|(?=[^\s=-]))([\"']?)(?!<redacted>)([^\s\"']+)")
DATABASE_CLIENTS = ("sshpass", "mysql", "mysqladmin", "mysqldump", "mysqlimport", "mariadb", "mongo", "mongosh",
                    "mongodump", "mongorestore", "mongoexport", "mongoimport")
CLIENT_PASSWORD_OPTION = re.compile(r"(?i:\b(" + "|".join(DATABASE_CLIENTS) + r"))\b([^|;&\n]*?)(?<!\S)-p(\s*)(?!<redacted>)([^\s\"']+)")
REDIS_PASSWORD_OPTION = re.compile(r"\b(redis-cli\b[^|;&\n]*?)(?<!\S)-a(\s+)(?!<redacted>)([^\s\"']+)")
KNOWN_PREFIX_TOKEN = re.compile(
    r"\b(?:sk-|sk_live_|sk_test_|rk_live_|ghp_|gho_|ghs_|ghu_|ghr_|github_pat_|xox[abposr]-|AKIA|ASIA|AIza|"
    r"glpat-|hf_|npm_|pypi-|SG\.)[A-Za-z0-9_\-.]{8,}")
JWT_LIKE = re.compile(r"\beyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]{5,}")
BASE64_JSON = re.compile(r"\beyJ[A-Za-z0-9+/_-]{8,}={0,2}")
AWS_SECRET_LIKE = re.compile(r"(?<![A-Za-z0-9/+=])(?=[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=]))(?=[^/\s]*?[0-9]|[A-Za-z0-9/+]*[0-9])(?=[A-Za-z0-9/+]*[a-z])(?=[A-Za-z0-9/+]*[A-Z])(?!/)[A-Za-z0-9/+]{40}")
LONG_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")
ENTROPY_CANDIDATE = re.compile(r"[A-Za-z0-9_+=-]{24,}")
MIN_TOKEN_ENTROPY_BITS = 3.5
MIN_PATH_SEGMENT_TOKEN_CHARS = 12
WEBHOOK_HOSTS = ("hooks.slack.com", "discord.com", "discordapp.com", "outlook.office.com", "webhook.office.com")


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
    """URL with userinfo, query, fragment, credential-looking path segments (or a webhook's whole path) replaced."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED
    host = parts.netloc.rsplit("@", 1)[-1]
    netloc = "%s@%s" % (REDACTED, host) if "@" in parts.netloc else parts.netloc
    if host.split(":", 1)[0].lower() in WEBHOOK_HOSTS and parts.path not in ("", "/"):
        path = "/" + REDACTED
    else:
        path = "/".join(REDACTED if looks_like_token(segment, MIN_PATH_SEGMENT_TOKEN_CHARS) else segment
                        for segment in parts.path.split("/"))
    return urlunsplit((parts.scheme, netloc, path, REDACTED if parts.query else "", REDACTED if parts.fragment else ""))


def redact_standalone_tokens(text: str) -> str:
    """Replace prefix-keyed, JWT, base64-JSON, AWS-style, hex, and high-entropy token-like runs."""
    text = KNOWN_PREFIX_TOKEN.sub(REDACTED, text)
    text = JWT_LIKE.sub(REDACTED, text)
    text = BASE64_JSON.sub(REDACTED, text)
    text = AWS_SECRET_LIKE.sub(REDACTED, text)
    text = LONG_HEX.sub(REDACTED, text)
    return ENTROPY_CANDIDATE.sub(lambda match: REDACTED if looks_like_token(match.group(0)) else match.group(0), text)


def redact_text(text: str, depth: int = 0) -> str:
    """Redacted copy of one command line, URL, or value (idempotent)."""
    redacted = str(text)
    if depth < MAX_NESTING:
        redacted = NESTED_SHELL_TEXT.sub(
            lambda match: "%s%s%s%s%s" % (match.group(1), match.group(2), match.group(3),
                                          redact_text(match.group(4), depth + 1), match.group(5)), redacted)
    redacted = URL_PATTERN.sub(lambda match: redact_url(match.group(0)), redacted)
    redacted = HEADER_VALUE.sub(lambda match: match.group(1) + match.group(2) + match.group(3) + REDACTED, redacted)
    redacted = BEARER_OR_BASIC.sub(lambda match: match.group(1) + " " + REDACTED, redacted)
    redacted = QUOTED_KEY_VALUE.sub(lambda match: match.group(1) + REDACTED + match.group(3), redacted)
    redacted = FLAG_VALUE.sub(lambda match: match.group(1) + match.group(2) + match.group(3) + REDACTED, redacted)
    redacted = KEY_EQUALS_VALUE.sub(lambda match: match.group(1) + "=" + match.group(2) + REDACTED, redacted)
    redacted = USER_OPTION.sub(lambda match: match.group(1) + match.group(2) + match.group(3) + REDACTED, redacted)
    redacted = CLIENT_PASSWORD_OPTION.sub(lambda match: "%s%s-p%s%s" % (match.group(1), match.group(2), match.group(3), REDACTED), redacted)
    redacted = REDIS_PASSWORD_OPTION.sub(lambda match: "%s-a%s%s" % (match.group(1), match.group(2), REDACTED), redacted)
    return redact_standalone_tokens(redacted)


def value_digest(text: str) -> str:
    """sha256 prefix of the UNREDACTED value (detects changes without storing the value)."""
    return hashlib.sha256(str(text).encode("utf-8", errors="replace")).hexdigest()[:DIGEST_HEX_CHARS]


def redact_with_digest(text: str) -> Tuple[str, str]:
    """(redacted text for humans, digest of the original for comparison)."""
    return redact_text(text), value_digest(text)


def redact_named_value(name: str, value: str) -> str:
    """Redact a value stored under a name (env var, plist key): the whole value when the name is secret-like."""
    if re.fullmatch(r"(?i)" + SECRET_NAME, str(name)):
        return REDACTED
    return redact_text(value)


def redact_argv(arguments: List[str]) -> List[str]:
    """Redact an argument list element by element, plus the value after a bare secret flag,
    `-u`/`--user`, and (for database/login clients) `-p`, or `-a` for redis-cli."""
    words = [str(argument) for argument in arguments]
    program = os.path.basename(words[0]).lower() if words else ""
    value_flags = {"-u", "--user"}
    if program in DATABASE_CLIENTS:
        value_flags.add("-p")
    if program == "redis-cli":
        value_flags.add("-a")
    redacted = []  # type: List[str]
    redact_next = False
    for index, word in enumerate(words):
        if redact_next and not word.startswith("-"):
            redacted.append(REDACTED)
            redact_next = False
            continue
        redact_next = bool(SECRET_FLAG_ONLY.match(word)) or word in value_flags
        if index and program in DATABASE_CLIENTS and word.startswith("-p") and len(word) > 2:
            redacted.append("-p" + REDACTED)
            continue
        redacted.append(redact_text(word))
    return redacted
