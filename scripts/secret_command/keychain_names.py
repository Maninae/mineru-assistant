"""Keychain lookups `/secret` needs, by NAME only: which secrets exist. Never reads a value.

- `list_secret_names` is exactly what `scripts/serve-secret.py --list` prints (reused by importing that
  script, so the two can never disagree).
- `secret_exists` asks `security find-generic-password` without `-w`/`-g`, which reads attributes only
  (no password, no ACL prompt); its output is discarded.

Python 3.9-compatible. Stdlib only.
"""

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType
from typing import List

ENGINE_ROOT = Path(__file__).resolve().parents[2]
SERVE_SECRET_SCRIPT = ENGINE_ROOT / "scripts" / "serve-secret.py"
SECURITY_BIN = "/usr/bin/security"
KEYCHAIN_ACCOUNT = "mineru"
SECRET_SERVICE_PREFIX = "mineru-secret-"
SECURITY_TIMEOUT_SECONDS = 15


def load_serve_secret_module() -> ModuleType:
    """Import scripts/serve-secret.py (hyphenated name, so by file path). Its import has no side effects."""
    spec = importlib.util.spec_from_file_location("serve_secret", str(SERVE_SECRET_SCRIPT))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def list_secret_names() -> List[str]:
    """Sorted names of stored secrets (the part after `mineru-secret-`)."""
    return load_serve_secret_module().list_secret_names()


def secret_exists(name: str) -> bool:
    """True when `mineru-secret-<name>` already has an item (attributes-only lookup)."""
    result = subprocess.run(
        [SECURITY_BIN, "find-generic-password", "-a", KEYCHAIN_ACCOUNT, "-s", SECRET_SERVICE_PREFIX + name],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=SECURITY_TIMEOUT_SECONDS,
    )
    return result.returncode == 0
