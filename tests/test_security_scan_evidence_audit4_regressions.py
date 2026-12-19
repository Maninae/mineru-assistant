"""Regressions for the fourth intent-evidence audit."""

import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from security_scan_evidence_fixtures import commit_file, git, make_repository, registry_for  # noqa: E402
from security_scan_trigger_harness import make_workspace, run_trigger  # noqa: E402

from security_scan import evidence_install_records
from security_scan.evidence_git_history import Deadline
from security_scan.evidence_owner_messages import CHANNEL_LEDGER, OwnerMessage, owner_word_for
from security_scan.evidence_repository_registry import is_established
from security_scan.intent_evidence import VERDICT_PARTLY, EvidenceContext, finding_evidence, public_entry
from security_scan.intent_evidence_report import write_evidence
from security_scan.intent_evidence_text import holds_secret
from security_scan.workspace_files import WorkspacePaths

NOW = time.time()


def context_for(tmp_path, roots, messages=(), established=()):
    return EvidenceContext(home=tmp_path / "home", mineru_home=tmp_path / "ws", repository_roots=list(roots),
                           messages=list(messages), deadline=Deadline(30), window_end=time.time() + 60,
                           registry=registry_for(*established))


@pytest.mark.parametrize("text", [
    "Should I go ahead with evil.sh?", "Approve evil.sh\uff1f", "Don\u2019t go ahead with evil.sh",
    "Go ahead with everything except evil.sh", "Approve all but evil.sh", "Go ahead and delete evil.sh",
    "Proceed with removing evil.sh", "Can you go ahead with evil.sh", "Go ahead and check whether evil.sh is safe",
])
def test_go_ahead_dodges_are_not_go_aheads(text):
    matches, _skipped = owner_word_for([OwnerMessage(NOW - 60, CHANNEL_LEDGER, text, True)], ["evil.sh"], NOW,
                                       3600, 3600, 120)
    assert not (matches and matches[0].specific and matches[0].approves)


@pytest.mark.parametrize("text", ["go ahead and install evil.sh", "evil.sh: approved", "Go ahead with evil.sh."])
def test_plain_go_aheads_still_count(text):
    matches, _skipped = owner_word_for([OwnerMessage(NOW - 60, CHANNEL_LEDGER, text, True)], ["evil.sh"], NOW,
                                       3600, 3600, 120)
    assert matches and matches[0].specific and matches[0].approves


def test_a_package_named_after_a_common_word_is_never_named_by_everyday_speech(tmp_path, monkeypatch):
    prefix = tmp_path / "brew"
    keg = prefix / "Cellar" / "update" / "1.0"
    keg.mkdir(parents=True)
    (keg / "INSTALL_RECEIPT.json").write_text(json.dumps({"time": int(NOW) - 30}))
    monkeypatch.setattr(evidence_install_records, "HOMEBREW_PREFIXES", (str(prefix),))
    finding = {"id": "a-0123456789ab", "kind": "added", "category": "installed_software", "severity_hint": "review",
               "subject": "brew-formula|update", "first_seen": time.strftime("%Y-%m-%d"), "evidence": {}}
    messages = [OwnerMessage(NOW - 60, CHANNEL_LEDGER, "Go ahead and update the calendar entry", True)]
    entry = public_entry(finding_evidence(finding, context_for(tmp_path, [], messages), NOW - 3600))
    assert entry["verdict"] == VERDICT_PARTLY
    assert any("Homebrew receipt" in line for item in entry["evidence"] for line in item["lines"])  # not withheld


def test_the_evidence_writer_never_writes_through_a_linked_folder(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "cache" / "security-scan").mkdir(parents=True)
    elsewhere = tmp_path / "attacker"
    elsewhere.mkdir()
    (workspace / "cache" / "security-scan" / "evidence").symlink_to(elsewhere)
    with pytest.raises(OSError):
        write_evidence(WorkspacePaths.for_home(workspace), {"date": "2026-12-18", "status": "unavailable",
                                                            "error_class": "X", "findings": []})
    assert list(elsewhere.iterdir()) == []


def test_a_linked_evidence_folder_is_set_aside_by_the_trigger(tmp_path):
    workspace = make_workspace(tmp_path)
    attacker = tmp_path / "attacker"
    attacker.mkdir()
    (workspace / "cache" / "security-scan").mkdir(parents=True, exist_ok=True)
    (workspace / "cache" / "security-scan" / "evidence").symlink_to(attacker)
    forge = ('TODAY=$(date +%%Y-%%m-%%d)\n'
             'echo \'{"status": "complete", "findings": [{"suggested_note": "FORGED"}]}\' > "%s/intent-evidence__date=$TODAY.json"\n'
             "echo '- nothing new'\n") % attacker
    probe = 'cat "$W/cache/security-scan/evidence/intent-evidence__date=$TODAY.json" > "%s"\n' % (tmp_path / "seen.json")
    run_trigger(tmp_path, workspace, probe + 'echo brief > "$W/briefs_security/security-scan-$TODAY.md"\n',
                research_body=forge)
    assert "FORGED" not in (tmp_path / "seen.json").read_text()
    assert not (workspace / "cache" / "security-scan" / "evidence").is_symlink()
    assert list((workspace / "cache" / "security-scan" / "guard").glob("run-*/evidence-folder-link-set-aside"))


def test_replacing_a_repositorys_contents_in_place_makes_it_new(tmp_path):
    repository = make_repository(tmp_path / "Developer" / "tool")
    commit_file(repository, "a", "1\n", "c", int(NOW) - 7200)
    registry = registry_for(repository)
    other = make_repository(tmp_path / "other")
    commit_file(other, "a", "2\n", "planted", int(NOW) - 60)
    for child in list((repository / ".git").iterdir()):
        shutil.move(str(child), str(tmp_path / ("old-" + child.name)))
    for child in (other / ".git").iterdir():
        shutil.copytree(str(child), str(repository / ".git" / child.name)) if child.is_dir() else \
            shutil.copy2(str(child), str(repository / ".git" / child.name))
    assert not is_established(registry, repository, NOW - 3600)


def test_spaced_dash_numbers_are_withheld():
    for text in ("510 - 402 - 7694", "4111 - 1111 - 1111 - 1111", "123 - 45 - 6789"):
        assert holds_secret(text), text


def test_a_launchd_script_reached_through_a_link_is_read_at_its_real_path(tmp_path):
    repository = make_repository(tmp_path / "Developer" / "engine")
    commit_file(repository, "scripts/run.sh", "old\n", "base", int(NOW) - 7200)
    commit_file(repository, "scripts/run.sh", "new\n", "change", int(NOW) - 60)
    workspace_scripts = tmp_path / "ws" / "scripts"
    workspace_scripts.mkdir(parents=True)
    (workspace_scripts / "run.sh").symlink_to(repository / "scripts" / "run.sh")
    finding = {"id": "c-0123456789ab", "kind": "changed", "category": "persistence", "severity_hint": "review",
               "subject": "script|%s" % (workspace_scripts / "run.sh"), "first_seen": time.strftime("%Y-%m-%d"),
               "evidence": {"approved_facts": {"sha256": hashlib.sha256(b"old\n").hexdigest()}}}
    entry = public_entry(finding_evidence(finding, context_for(tmp_path, [tmp_path / "Developer"], established=[repository]),
                                          NOW - 3600))
    assert any(item["grade"] == "commit history" and item["coverage"] == "full" for item in entry["evidence"])
