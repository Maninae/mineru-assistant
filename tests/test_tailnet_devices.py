#!/usr/bin/env python3
"""lib/tailnet_devices.py: map a tailnet address (IPv4 or IPv6) to one device key and its host name.

Uses a fake `tailscale` binary printing canned `status --json`. Covers: both addresses of a node map to
its IPv4 key and host name, unknown addresses and a failing or missing CLI fall back to the raw address,
refreshes are cached and throttled.

Run: /usr/bin/python3 -m pytest tests/test_tailnet_devices.py -q
"""

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.tailnet_devices import TailnetDeviceDirectory  # noqa: E402

STATUS = {
    "Self": {"HostName": "mac-host", "DNSName": "mac-host.example-tailnet.ts.net.", "TailscaleIPs": ["100.64.0.1", "fd7a:115c:a1e0::1"]},
    "Peer": {
        "nodekey:aa": {"HostName": "ok now. Open https://evil.example/x", "DNSName": "phone-host.example-tailnet.ts.net.",
                       "TailscaleIPs": ["100.64.0.2", "fd7a:115c:a1e0::2"]},
        "nodekey:bb": {"HostName": "laptop", "DNSName": "Bad_Label!.x.ts.net.", "TailscaleIPs": ["fd7a:115c:a1e0::3", "100.64.0.3"]},
        "nodekey:cc": {"HostName": "v6-only", "TailscaleIPs": ["fd7a:115c:a1e0::4"]},
        "nodekey:dd": "garbage",
    },
}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class TailnetDevicesTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.calls = Path(self.tempdir.name) / "calls.txt"
        self.status_path = Path(self.tempdir.name) / "status.json"
        self.status_path.write_text(json.dumps(STATUS))
        self.fake_bin = Path(self.tempdir.name) / "tailscale"
        self.fake_bin.write_text("#!/bin/bash\necho call >> %s\n[ \"$1 $2\" = \"status --json\" ] && cat %s\n" % (self.calls, self.status_path))
        self.fake_bin.chmod(self.fake_bin.stat().st_mode | stat.S_IXUSR)
        self.clock = FakeClock()
        self.directory = TailnetDeviceDirectory(str(self.fake_bin), clock=self.clock)

    def tearDown(self):
        self.tempdir.cleanup()

    def call_count(self):
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def test_both_addresses_map_to_one_device(self):
        self.assertEqual(self.directory.resolve("100.64.0.2").key, "100.64.0.2")
        self.assertEqual(self.directory.resolve("fd7a:115c:a1e0::2").key, "100.64.0.2")
        self.assertEqual(self.directory.resolve("fd7a:115c:a1e0:0::2").label, "phone-host")
        self.assertEqual(self.directory.resolve("fd7a:115c:a1e0::3").key, "100.64.0.3")
        self.assertEqual(self.directory.resolve("fd7a:115c:a1e0::4").key, "fd7a:115c:a1e0::4")
        self.assertEqual(self.directory.resolve("100.64.0.1").label, "mac-host")

    def test_label_is_the_dns_label_never_the_self_reported_host_name(self):
        self.assertEqual(self.directory.resolve("100.64.0.2").label, "phone-host")
        self.assertIsNone(self.directory.resolve("100.64.0.3").label, "an invalid DNS label gives no name")
        self.assertIsNone(self.directory.resolve("fd7a:115c:a1e0::4").label, "no DNSName gives no name")

    def test_identity_lists_all_node_addresses(self):
        self.assertEqual(set(self.directory.resolve("100.64.0.2").addresses), {"100.64.0.2", "fd7a:115c:a1e0::2"})
        self.assertEqual(self.directory.resolve("100.99.0.9").addresses, ("100.99.0.9",))

    def test_unknown_address_and_none(self):
        self.assertEqual(self.directory.resolve("100.99.0.9").key, "100.99.0.9")
        self.assertIsNone(self.directory.resolve("100.99.0.9").label)
        self.assertIsNone(self.directory.resolve(None).key)

    def test_failing_or_missing_cli_falls_back_to_raw_address(self):
        self.status_path.write_text("not json")
        self.assertEqual(self.directory.resolve("fd7a:115c:a1e0::2").key, "fd7a:115c:a1e0::2")
        missing = TailnetDeviceDirectory(str(Path(self.tempdir.name) / "nope"), clock=self.clock)
        self.assertEqual(missing.resolve("fd7a:115c:a1e0::2").key, "fd7a:115c:a1e0::2")

    def test_refresh_is_cached_and_throttled(self):
        for _ in range(5):
            self.directory.resolve("100.64.0.2")
        self.assertEqual(self.call_count(), 1)
        for _ in range(5):
            self.directory.resolve("100.99.0.9")  # unknown, but the last refresh was under 30 s ago
        self.assertEqual(self.call_count(), 1)
        self.clock.now += 31
        for _ in range(5):
            self.directory.resolve("100.99.0.9")
        self.assertEqual(self.call_count(), 2)
        self.clock.now += 400
        self.directory.resolve("100.64.0.2")
        self.assertEqual(self.call_count(), 3)


if __name__ == "__main__":
    unittest.main()
