#!/usr/bin/env python3
"""The hash-checked app shell (app/shell_manifest.py, static/sw.js; contract #21).

- The rendered `sw.js` lists every shell file with its real SHA-256, and no lock-screen or /secret file.
- One changed byte changes `sw.js` and the build id.
- `/sw.js` is `no-cache`; shell files carry a strong ETag, answer 304 to it, and gzip only when accepted.
- Every response carries `X-App-Build`.

Run: python3 -m pytest tests/test_shell_manifest.py -q
"""

import gzip
import hashlib
import json
import re
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_http_security import _HttpTestCaseBase  # noqa: E402

import shell_manifest  # noqa: E402
from config import STATIC_DIR  # noqa: E402

MANIFEST_RE = re.compile(r"const SHELL_BUILD = (\{.*?\});\n", re.S)


def manifest_from_sw(sw_bytes: bytes) -> dict:
    match = MANIFEST_RE.search(sw_bytes.decode("utf-8"))
    assert match, "no compiled SHELL_BUILD in sw.js"
    return json.loads(match.group(1))


class ShellManifestUnitTest(_HttpTestCaseBase):
    def setUp(self):
        super().setUp()
        self.addCleanup(shell_manifest.rebuild)

    def test_manifest_hashes_match_the_files(self):
        build = shell_manifest.rebuild()
        compiled = manifest_from_sw(build.service_worker)
        self.assertEqual(compiled["build_id"], build.build_id)
        self.assertEqual(compiled["files"], build.manifest)
        self.assertEqual(compiled["files"]["/"], hashlib.sha256((STATIC_DIR / "index.html").read_bytes()).hexdigest())
        for path, digest in compiled["files"].items():
            if path.startswith("/static/"):
                on_disk = STATIC_DIR / path[len("/static/"):]
                self.assertEqual(hashlib.sha256(on_disk.read_bytes()).hexdigest(), digest, path)
        self.assertIn("/static/js/chat.js", compiled["files"])
        self.assertIn("/static/vendor/purify.min.js", compiled["files"])
        self.assertIn("/manifest.webmanifest", compiled["files"])
        for js_file in (STATIC_DIR / "js").glob("*.js"):
            if js_file.name != "lock.js":
                self.assertIn("/static/js/" + js_file.name, compiled["files"])

    def test_no_lock_or_secret_file_is_in_the_shell(self):
        files = shell_manifest.rebuild().manifest
        for path in files:
            self.assertNotIn("lock", path.rsplit("/", 1)[-1], path)
            self.assertNotIn("secret", path, path)
        self.assertNotIn("/static/sw.js", files)
        self.assertNotIn("/static/index.html", files)

    def test_one_changed_byte_changes_sw_and_build_id(self):
        with tempfile.TemporaryDirectory() as scratch:
            copy = Path(scratch) / "static"
            shutil.copytree(STATIC_DIR, copy)
            before = shell_manifest.build_shell(copy)
            target = copy / "js" / "chat.js"
            target.write_bytes(target.read_bytes() + b" ")
            after = shell_manifest.build_shell(copy)
            self.assertNotEqual(before.build_id, after.build_id)
            self.assertNotEqual(before.service_worker, after.service_worker)
            lock_file = copy / "js" / "lock.js"
            lock_file.write_bytes(lock_file.read_bytes() + b" ")
            self.assertEqual(shell_manifest.build_shell(copy).build_id, after.build_id)   # not shell

    def test_sw_template_without_placeholder_refuses(self):
        with self.assertRaises(ValueError):
            shell_manifest.ShellBuild({}, "const SHELL_BUILD = {};")


class ShellHttpTest(_HttpTestCaseBase):
    def test_sw_is_no_cache_and_compiled(self):
        status, headers, body = self.fx.request("GET", "/sw.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-cache")
        self.assertTrue(headers["Content-Type"].startswith("application/javascript"))
        self.assertEqual(manifest_from_sw(body)["build_id"], headers["X-App-Build"])

    def test_etag_and_304(self):
        status, headers, body = self.fx.request("GET", "/static/js/chat.js")
        self.assertEqual(status, 200)
        etag = headers["ETag"]
        self.assertRegex(etag, r'^"[0-9a-f]{32}"$')
        self.assertEqual(body, (STATIC_DIR / "js" / "chat.js").read_bytes())
        status, headers, body = self.fx.request("GET", "/static/js/chat.js", extra_headers={"If-None-Match": etag})
        self.assertEqual((status, body), (304, b""))
        self.assertEqual(headers["ETag"], etag)
        self.assertIn("Content-Security-Policy", headers)

    def test_gzip_only_when_accepted(self):
        raw = (STATIC_DIR / "js" / "chat.js").read_bytes()
        status, headers, body = self.fx.request("GET", "/static/js/chat.js", extra_headers={"Accept-Encoding": "gzip, br"})
        self.assertEqual((status, headers.get("Content-Encoding")), (200, "gzip"))
        self.assertEqual(gzip.decompress(body), raw)
        self.assertEqual(int(headers["Content-Length"]), len(body))
        for refusal in ("identity", "gzip;q=0", ""):
            status, headers, body = self.fx.request("GET", "/static/js/chat.js",
                                                    extra_headers={"Accept-Encoding": refusal} if refusal else None)
            self.assertNotIn("Content-Encoding", headers, refusal)
            self.assertEqual(body, raw)

    def test_root_and_manifest_come_from_the_snapshot(self):
        status, headers, body = self.fx.request("GET", "/", extra_headers={"Accept": "text/html"})
        self.assertEqual(status, 200)
        self.assertEqual(body, (STATIC_DIR / "index.html").read_bytes())
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-App-Page"], "shell")
        status, headers, _ = self.fx.request("GET", "/manifest.webmanifest")
        self.assertEqual(status, 200)
        self.assertIn("ETag", headers)

    def test_lock_files_still_served_from_disk_without_etag(self):
        status, headers, _ = self.fx.request("GET", "/static/js/lock.js")
        self.assertEqual(status, 200)
        self.assertNotIn("ETag", headers)

    def test_every_response_carries_the_build(self):
        for path in ("/api/feeds", "/api/nope", "/static/css/chat.css"):
            _, headers, _ = self.fx.request("GET", path)
            self.assertRegex(headers["X-App-Build"], r"^[0-9a-f]{16}$", path)


if __name__ == "__main__":
    import unittest
    unittest.main()
