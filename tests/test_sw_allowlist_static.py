#!/usr/bin/env python3
"""Static checks of static/sw.js's fetch allowlist and cache rules (contract #21).

The worker runs in a browser, so these read its source: the network-only prefixes,
the early returns before `respondWith`, the hash check on read, the `X-App-Page`
check for `/`, the empty-cache install, and that sw.js never stores itself.
The browser-level behavior is covered by tests/frontend/test_fast_start_smoke.py.

Run: python3 -m pytest tests/test_sw_allowlist_static.py -q
"""

import re
import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"
SW_SOURCE = (APP_DIR / "static" / "sw.js").read_text(encoding="utf-8")


def fetch_handler_source() -> str:
    start = SW_SOURCE.index("self.addEventListener('fetch'")
    return SW_SOURCE[start:SW_SOURCE.index("\n});", start)]


class SwAllowlistTest(unittest.TestCase):
    def test_network_only_prefixes(self):
        match = re.search(r"const NETWORK_ONLY_PREFIXES = \[([^\]]*)\]", SW_SOURCE)
        self.assertIsNotNone(match)
        prefixes = re.findall(r"'([^']+)'", match.group(1))
        for required in ("/api/", "/raw/", "/sandbox/", "/lock", "/secret"):
            self.assertIn(required, prefixes)

    def test_fetch_returns_before_respond_with_for_bypassed_requests(self):
        handler = fetch_handler_source()
        first_respond = handler.index("event.respondWith")
        for guard in ("request.method !== 'GET'", "url.origin !== self.location.origin", "if (url.search) return;",
                      "if (isNetworkOnlyPath(path)) return;"):
            self.assertIn(guard, handler)
            self.assertLess(handler.index(guard), first_respond, guard)
        # Navigations other than `/` (e.g. /secret, /lock) go to the network untouched.
        self.assertIn("if (path !== SHELL_PATH) return;", handler)
        # Subresources must be in the compiled manifest.
        self.assertIn("hasOwnProperty.call(SHELL_FILES, path)", handler)

    def test_hash_checked_on_read_and_write(self):
        self.assertIn("await sha256Hex(body) === SHELL_FILES[path]", SW_SOURCE)
        self.assertIn("await cache.delete(path);", SW_SOURCE)
        self.assertIn("if (await sha256Hex(body) !== SHELL_FILES[path]) return null;", SW_SOURCE)
        self.assertIn("response.type !== 'basic'", SW_SOURCE)
        self.assertIn("response.redirected", SW_SOURCE)
        self.assertIn("response.headers.get('X-App-Page') !== APP_PAGE_SHELL", SW_SOURCE)

    def test_install_starts_empty_and_activate_wipes_others(self):
        self.assertIn("await caches.delete(SHELL_CACHE);", SW_SOURCE)
        self.assertIn("cache: 'reload'", SW_SOURCE)
        self.assertIn("keys.filter((key) => key !== SHELL_CACHE", SW_SOURCE)

    def test_placeholder_and_self_never_cached(self):
        self.assertIn("const SHELL_BUILD = /*__SHELL_MANIFEST__*/null;", SW_SOURCE)
        self.assertNotIn("'/sw.js'", SW_SOURCE)

    def test_no_background_sync_or_posts(self):
        for forbidden in ("addEventListener('sync'", "addEventListener('periodicsync'", "method: 'POST'"):
            self.assertNotIn(forbidden, SW_SOURCE)


if __name__ == "__main__":
    unittest.main()
