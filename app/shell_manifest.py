"""The app shell's file list with SHA-256 hashes, the `sw.js` it is compiled into, and in-memory static serving (contract #21).

At first use (server startup) every shell file is read ONCE into memory:
`/` (index.html), everything under `static/js`, `static/css`, `static/vendor`
and `static/icons`, and `/manifest.webmanifest`, minus the lock screen's own
files (`css/lock.css`, `js/lock.js`; `lock.html` is not in those dirs) and
anything under `static/secret/`. The served bytes are exactly the hashed ones,
so a service worker that checks a hash always gets bytes that match.

- `build_id` = the first 16 hex chars of the SHA-256 of the sorted manifest.
  Any shell byte that changes changes `sw.js`, which is what makes browsers
  update the worker (no manual version bump).
- `sw.js` is the trust root: rendered from `static/sw.js` by replacing the
  `/*__SHELL_MANIFEST__*/` placeholder, served `Cache-Control: no-cache` and
  never put in Cache Storage by the worker itself.
- Shell responses get a strong `ETag` (the file's hash) with 304 on a matching
  `If-None-Match`, and a gzip body (compressed once) when the request accepts it.
- Editing a shell file needs a server restart to be served: the snapshot is
  what the manifest describes.

Python 3.9, stdlib only.
"""

import gzip
import hashlib
import json
import threading
from pathlib import Path
from typing import Dict, Optional, Tuple

from config import STATIC_DIR

SHELL_DIRS = ("js", "css", "vendor", "icons")
# Lock-screen and /secret files never enter the shell (they must never run beside, or as, the app).
EXCLUDED_STATIC_RELPATHS = frozenset({"css/lock.css", "js/lock.js"})
EXCLUDED_STATIC_PREFIXES = ("secret/",)
ROOT_URL_PATH = "/"
ROOT_FILE = "index.html"
MANIFEST_URL_PATH = "/manifest.webmanifest"
MANIFEST_FILE = "manifest.webmanifest"
SERVICE_WORKER_FILE = "sw.js"
SW_PLACEHOLDER = "/*__SHELL_MANIFEST__*/null"
BUILD_ID_HEX_CHARS = 16
# Below this size gzip saves too little to bother (icons are already compressed anyway).
GZIP_MIN_BYTES = 1024
GZIP_LEVEL = 6
COMPRESSIBLE_SUFFIXES = frozenset({".js", ".css", ".html", ".svg", ".webmanifest", ".json"})


class ShellAsset:
    """One shell file as served: bytes, hash, ETag and (when worth it) a gzip copy."""

    def __init__(self, url_path: str, body: bytes, suffix: str) -> None:
        self.url_path = url_path
        self.body = body
        self.sha256 = hashlib.sha256(body).hexdigest()
        self.etag = '"%s"' % self.sha256[:32]
        self.gzip_body: Optional[bytes] = None
        if suffix in COMPRESSIBLE_SUFFIXES and len(body) >= GZIP_MIN_BYTES:
            # mtime=0: the compressed bytes depend only on the content.
            self.gzip_body = gzip.compress(body, compresslevel=GZIP_LEVEL, mtime=0)


class ShellBuild:
    """The manifest `{url_path: sha256}`, its build id, the assets and the rendered service worker."""

    def __init__(self, assets: Dict[str, ShellAsset], sw_template: str) -> None:
        self.assets = assets
        self.manifest = {path: asset.sha256 for path, asset in sorted(assets.items())}
        manifest_json = json.dumps(self.manifest, sort_keys=True, separators=(",", ":"))
        self.build_id = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()[:BUILD_ID_HEX_CHARS]
        payload = json.dumps({"build_id": self.build_id, "files": self.manifest}, sort_keys=True)
        if SW_PLACEHOLDER not in sw_template:
            raise ValueError("sw.js has no %s placeholder" % SW_PLACEHOLDER)
        self.service_worker = sw_template.replace(SW_PLACEHOLDER, payload, 1).encode("utf-8")


def is_shell_static_relpath(relpath: str) -> bool:
    """True for a path under static/ that belongs in the shell (see the module docstring)."""
    if relpath in EXCLUDED_STATIC_RELPATHS or relpath.startswith(EXCLUDED_STATIC_PREFIXES):
        return False
    return relpath.split("/", 1)[0] in SHELL_DIRS


def collect_shell_assets(static_dir: Path) -> Dict[str, ShellAsset]:
    """Read every shell file under `static_dir` (regular files only, symlinks skipped)."""
    assets: Dict[str, ShellAsset] = {}
    root_file = static_dir / ROOT_FILE
    assets[ROOT_URL_PATH] = ShellAsset(ROOT_URL_PATH, root_file.read_bytes(), ".html")
    manifest_file = static_dir / MANIFEST_FILE
    assets[MANIFEST_URL_PATH] = ShellAsset(MANIFEST_URL_PATH, manifest_file.read_bytes(), ".webmanifest")
    for top in SHELL_DIRS:
        for candidate in sorted((static_dir / top).rglob("*")):
            if candidate.is_symlink() or not candidate.is_file() or candidate.name.startswith("."):
                continue
            relpath = candidate.relative_to(static_dir).as_posix()
            if not is_shell_static_relpath(relpath):
                continue
            url_path = "/static/" + relpath
            assets[url_path] = ShellAsset(url_path, candidate.read_bytes(), candidate.suffix.lower())
    return assets


def build_shell(static_dir: Path) -> ShellBuild:
    """Hash the shell under `static_dir` and render its service worker."""
    sw_template = (static_dir / SERVICE_WORKER_FILE).read_text(encoding="utf-8")
    return ShellBuild(collect_shell_assets(static_dir), sw_template)


CURRENT_BUILD: Optional[ShellBuild] = None
BUILD_LOCK = threading.Lock()


def current_build() -> ShellBuild:
    """The process's shell build (built from STATIC_DIR on first use)."""
    global CURRENT_BUILD
    with BUILD_LOCK:
        if CURRENT_BUILD is None:
            CURRENT_BUILD = build_shell(STATIC_DIR)
        return CURRENT_BUILD


def rebuild(static_dir: Optional[Path] = None) -> ShellBuild:
    """Re-read the shell (tests; production builds once per process)."""
    global CURRENT_BUILD
    with BUILD_LOCK:
        CURRENT_BUILD = build_shell(static_dir or STATIC_DIR)
        return CURRENT_BUILD


def current_build_id() -> str:
    """Short build id for `X-App-Build` and the startup log."""
    return current_build().build_id


def manifest_size() -> int:
    """How many files the shell manifest lists."""
    return len(current_build().manifest)


def accepts_gzip(headers) -> bool:
    """True when `Accept-Encoding` lists gzip without `q=0`."""
    raw = (headers.get("Accept-Encoding") if headers is not None else None) or ""
    for part in raw.lower().split(","):
        token, _, params = part.strip().partition(";")
        if token.strip() not in ("gzip", "*"):
            continue
        quality = params.strip()
        if quality.startswith("q="):
            try:
                if float(quality[2:]) <= 0:
                    continue
            except ValueError:
                continue
        return True
    return False


def if_none_match_hits(headers, etag: str) -> bool:
    """True when `If-None-Match` names this strong ETag (or `*`)."""
    raw = (headers.get("If-None-Match") if headers is not None else None) or ""
    candidates = [value.strip() for value in raw.split(",")]
    return etag in candidates or "*" in candidates


def shell_asset_response(url_path: str, content_type: str, cache_control: str,
                         headers) -> Optional[Tuple[int, Dict[str, str], bytes]]:
    """The in-memory response for a shell file (200, gzip 200, or 304), or None when `url_path` is not shell.

    Security headers are added by the caller (`apply_security_headers`).
    """
    asset = current_build().assets.get(url_path)
    if asset is None:
        return None
    response_headers = {
        "Content-Type": content_type,
        "Cache-Control": cache_control,
        "ETag": asset.etag,
        "Vary": "Accept-Encoding",
    }
    if if_none_match_hits(headers, asset.etag):
        return 304, response_headers, b""
    body = asset.body
    if asset.gzip_body is not None and accepts_gzip(headers):
        body = asset.gzip_body
        response_headers["Content-Encoding"] = "gzip"
    response_headers["Content-Length"] = str(len(body))
    return 200, response_headers, body
