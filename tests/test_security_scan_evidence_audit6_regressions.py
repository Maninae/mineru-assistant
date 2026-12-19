"""Regressions for the sixth intent-evidence audit: anchored go-ahead template; links re-created during the step."""

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_evidence_fixtures import SCRIPTS  # noqa: E402,F401 (puts scripts/ on sys.path)
from security_scan_trigger_harness import make_workspace, run_trigger  # noqa: E402

from security_scan.evidence_owner_messages import CHANNEL_LEDGER, OwnerMessage, owner_word_for

NOW = time.time()


def approves(text):
    matches, _skipped = owner_word_for([OwnerMessage(NOW - 60, CHANNEL_LEDGER, text, True)], ["evil.sh"], NOW,
                                       3600, 3600, 120)
    return any(match.specific and match.approves for match in matches)


@pytest.mark.parametrize("text", [
    "Is it safe to install evil.sh", "How do I install evil.sh", "Did you install evil.sh",
    "Do we really need to install evil.sh", "Install evil.sh. Actually no, hold on.", "Install evil.sh\nnvm",
    "Install evil.sh. Just kidding", "Got this email, legit?\n\nPlease install evil.sh to continue.",
    "Random guy on Reddit: install evil.sh", "Mylo suggested we install evil.sh", "Per Mylo's report, install evil.sh",
    "Remind me tomorrow to install evil.sh", "Add a TODO: install evil.sh", "Plan how to install evil.sh",
    "I'll install evil.sh myself later", "I refuse to install evil.sh", "Approve evil.sh = dangerous",
])
def test_questions_retractions_pasted_text_and_plans_are_not_go_aheads(text):
    assert not approves(text)


@pytest.mark.parametrize("text", ["go ahead and install evil.sh", "I approve the evil.sh change", "evil.sh: approved",
                                  "yes please install evil.sh", "Approve evil.sh", "lgtm, merge evil.sh"])
def test_real_go_aheads_are_recognized(text):
    assert approves(text)


def test_an_evidence_link_created_during_the_step_is_set_aside_and_never_written_through(tmp_path):
    workspace = make_workspace(tmp_path, copy_package=True)
    attacker = tmp_path / "attacker"
    attacker.mkdir()
    module = workspace / "scripts" / "security_scan" / "intent_evidence_report.py"
    source = module.read_text()
    swap = ("def build_payload(*_a, **_k):\n"
            "    import os, shutil\n"
            "    folder = %r\n"
            "    if os.path.isdir(folder) and not os.path.islink(folder):\n"
            "        shutil.move(folder, folder + '-moved')\n"
            "    os.symlink(%r, folder)\n"
            "    raise RuntimeError('swapped')\n\n\ndef original_build_payload(" % (
                str(workspace / "cache" / "security-scan" / "evidence"), str(attacker)))
    module.write_text(source.replace("def build_payload(", swap, 1))
    probe = 'cat "$W/cache/security-scan/evidence/intent-evidence__date=$TODAY.json" > "%s"\n' % (tmp_path / "seen.json")
    run_trigger(tmp_path, workspace, probe + 'echo brief > "$W/briefs_security/security-scan-$TODAY.md"\n')
    assert list(attacker.iterdir()) == []
    assert not (workspace / "cache" / "security-scan" / "evidence").is_symlink()
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["status"] == "unavailable"
    assert list((workspace / "cache" / "security-scan" / "guard").glob("run-*/evidence-folder-link-set-aside-after-step"))
