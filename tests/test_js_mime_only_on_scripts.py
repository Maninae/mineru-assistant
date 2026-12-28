#!/usr/bin/env python3
"""Rogue service-worker defense (contract #21): only the app's own script files answer with a JavaScript MIME type.

Registering a service worker needs a same-origin URL that answers with a JS MIME
type, and its scope can never be wider than the script's folder (no route sends
`Service-Worker-Allowed`). So the only JS answers are `/sw.js` (scope `/`) and the
fixed `.js` files under `static/js/`, `static/vendor/` and `static/secret/`; no
library, raw, sandbox, API or chat route may ever produce one.

Run: python3 -m pytest tests/test_js_mime_only_on_scripts.py -q
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_http_security import _HttpTestCaseBase  # noqa: E402

import config  # noqa: E402
import handlers  # noqa: E402

JS_MARKERS = ("javascript", "ecmascript", "jscript", "livescript")
SCRIPT_DIRS = ("js", "vendor", "secret")


def is_js_mime(content_type: str) -> bool:
    lowered = (content_type or "").lower()
    return any(marker in lowered for marker in JS_MARKERS)


class JsMimeTableTest(_HttpTestCaseBase):
    def test_library_mime_table_has_no_script_type(self):
        for extension, mime in config.MIME_TYPES.items():
            self.assertFalse(is_js_mime(mime), extension)
        for extension in config.ALLOWED_EXTENSIONS:
            self.assertNotIn(extension.lower(), (".js", ".mjs", ".cjs"), extension)

    def test_static_table_maps_only_dot_js_to_script(self):
        for extension, mime in handlers.STATIC_MIME_TYPES.items():
            self.assertEqual(is_js_mime(mime), extension == ".js", extension)

    def test_static_js_files_live_only_in_script_dirs(self):
        for candidate in config.STATIC_DIR.rglob("*"):
            if not candidate.is_file() or candidate.suffix.lower() != ".js":
                continue
            relpath = candidate.relative_to(config.STATIC_DIR).as_posix()
            self.assertTrue(relpath == "sw.js" or relpath.split("/", 1)[0] in SCRIPT_DIRS, relpath)


class JsMimeHttpTest(_HttpTestCaseBase):
    NON_SCRIPT_PATHS = [
        "/", "/lock", "/secret", "/manifest.webmanifest", "/api/feeds", "/api/pulse", "/api/today",
        "/api/library/reports", "/raw/library/reports/x.js", "/sandbox/library/creations/x.js",
        "/api/chat/events?tail=1", "/api/chat/stream", "/api/chat/media/0123456789abcdef01234567",
        "/api/push/vapid-key", "/static/css/chat.css", "/static/icons/favicon.svg", "/static/nope.js",
        "/static/../server.py", "/api/does-not-exist",
    ]

    def test_no_other_route_answers_with_a_script_type(self):
        for path in self.NON_SCRIPT_PATHS:
            status, headers, _ = self.fx.request("GET", path, extra_headers={"Accept": "text/html"})
            self.assertFalse(is_js_mime(headers.get("Content-Type", "")), "%s %s" % (path, status))
            self.assertNotIn("Service-Worker-Allowed", headers, path)

    def test_the_script_routes(self):
        for path in ("/sw.js", "/static/js/chat.js", "/static/vendor/purify.min.js", "/static/secret/form.js"):
            status, headers, _ = self.fx.request("GET", path)
            self.assertEqual(status, 200, path)
            self.assertTrue(is_js_mime(headers["Content-Type"]), path)
            self.assertNotIn("Service-Worker-Allowed", headers, path)


if __name__ == "__main__":
    import unittest
    unittest.main()
