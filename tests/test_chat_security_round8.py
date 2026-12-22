#!/usr/bin/env python3
"""Regression test for the web app nit n37 of security audit round 8 (test_r8_<id>_...).

- n37 with NO lockout file and writes refused, failures still accumulate and open windows
      (the in-memory floor is dropped only when the file appeared, disappeared or changed
      since the failure was recorded).
n38-n42 are browser behaviour: frontend/drive_r6_modeswitch.py (test_r8_*) and the auditor's drive_r8.py.

Run: python3 -m pytest tests/test_chat_security_round8.py -q
"""

import errno
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_chat_security_round6 import R6Base  # noqa: E402

import unlock_gate  # noqa: E402


class R8N37NoFileFloorTest(R6Base):
    def test_r8_n37_no_file_and_refused_writes_still_lock_out(self):
        unlock_gate.reset_lockout()
        unlock_gate.UNLOCK_LOCKOUT_PATH.unlink()
        with mock.patch.object(unlock_gate, "save_lockout_state", side_effect=OSError(errno.EROFS, "read-only")):
            statuses = [self.unlock_status()[0] for _ in range(12)]
            self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 4.0)
        self.assertEqual(statuses, [401] * 4 + [429] * 8)
        unlock_gate.reset_lockout()

    def test_r8_n37_the_floor_still_goes_when_the_file_appears(self):
        unlock_gate.reset_lockout()
        unlock_gate.UNLOCK_LOCKOUT_PATH.unlink()
        with mock.patch.object(unlock_gate, "save_lockout_state", side_effect=OSError(errno.EROFS, "read-only")):
            for _ in range(2):
                unlock_gate.record_failed_unlock()   # grace failures: no window, the floor is "expired" at once
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 2.0)   # file still absent: kept
        unlock_gate.save_lockout_state({"fail_count": 0.0, "locked_until": 0.0})   # the operator writes a reset
        self.assertEqual(unlock_gate.load_lockout_state()["fail_count"], 0.0)
