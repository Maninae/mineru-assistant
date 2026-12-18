"""Read and validate the web app's public base URL, the one per-install value `/secret` links need.

The web app binds loopback and is exposed by `tailscale serve`, so only the operator knows the address the
phone uses. It lives in `$MINERU_HOME/config/secret-command.json` (example:
`engine/config/secret-command.example.json`):

    {"webapp_base_url": "https://your-mac.your-tailnet.ts.net:8443"}

- https only, except plain http to loopback (local testing).
- Scheme + host[:port] only: no user, path, query or fragment, so a link can never point anywhere but
  `<base>/secret#<token>`.

Python 3.9-compatible. Stdlib only.
"""

import json
import urllib.parse
from pathlib import Path

CONFIG_FILE_NAME = "secret-command.json"
BASE_URL_KEY = "webapp_base_url"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost"}


class BaseUrlConfigError(Exception):
    """The base URL is missing or unusable; the message is a short operator-facing reason."""


def config_path(mineru_home: Path) -> Path:
    return mineru_home / "config" / CONFIG_FILE_NAME


def validate_base_url(raw_url: object) -> str:
    """Return `scheme://host[:port]` or raise BaseUrlConfigError."""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise BaseUrlConfigError("%s is empty" % BASE_URL_KEY)
    parts = urllib.parse.urlsplit(raw_url.strip())
    hostname = parts.hostname or ""
    if parts.scheme == "http" and hostname not in LOOPBACK_HOSTS:
        raise BaseUrlConfigError("%s must use https (plain http only for 127.0.0.1)" % BASE_URL_KEY)
    if parts.scheme not in ("https", "http"):
        raise BaseUrlConfigError("%s must start with https://" % BASE_URL_KEY)
    if not hostname or parts.username or parts.password:
        raise BaseUrlConfigError("%s needs a plain host (no user or password)" % BASE_URL_KEY)
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise BaseUrlConfigError("%s must be just scheme://host[:port]" % BASE_URL_KEY)
    try:
        parts.port  # raises ValueError for a malformed port
    except ValueError:
        raise BaseUrlConfigError("%s has a malformed port" % BASE_URL_KEY)
    return "%s://%s" % (parts.scheme, parts.netloc)


def load_webapp_base_url(mineru_home: Path) -> str:
    """The validated base URL from the config file, or BaseUrlConfigError with the reason."""
    path = config_path(mineru_home)
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise BaseUrlConfigError("web app address not configured (add %s to config/%s)" % (BASE_URL_KEY, CONFIG_FILE_NAME))
    except (OSError, ValueError):
        raise BaseUrlConfigError("config/%s is unreadable or not JSON" % CONFIG_FILE_NAME)
    if not isinstance(parsed, dict):
        raise BaseUrlConfigError("config/%s must be a JSON object" % CONFIG_FILE_NAME)
    return validate_base_url(parsed.get(BASE_URL_KEY))
