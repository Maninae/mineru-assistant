"""Regressions for the fifth intent-evidence audit: a go-ahead is recognized by a positive template, not by missing words."""

import json
import time

import pytest

from security_scan_evidence_fixtures import SCRIPTS  # noqa: F401 (puts scripts/ on sys.path)

from security_scan.evidence_git_history import Deadline
from security_scan.evidence_owner_messages import CHANNEL_LEDGER, OwnerMessage, load_owner_messages, owner_word_for
from security_scan.intent_evidence_text import holds_secret

NOW = time.time()


def approves(*texts_with_ages):
    messages = [OwnerMessage(NOW - age, CHANNEL_LEDGER, text, True) for text, age in texts_with_ages]
    matches, _skipped = owner_word_for(messages, ["evil.sh"], NOW, 3600, 3600, 120)
    return any(match.specific and match.approves for match in matches)


@pytest.mark.parametrize("text", [
    "Go ahead and trash evil.sh", "Go ahead and look at evil.sh", "Go ahead and review evil.sh", "Go ahead and test evil.sh",
    "If evil.sh is safe, go ahead with evil.sh", "Go ahead and install evil.sh only if Brendan confirms",
    "Go ahead and install evil.sh unless it touches launchd", "go ahead with everything aside from evil.sh",
    "Hey, should we go ahead with evil.sh", "Mineru, can you go ahead and install evil.sh", "Ok to go ahead with evil.sh",
    "Wondering if we should go ahead with evil.sh", "Go ahead with evil.sh\u061f", "Go ahead with evil.sh \U0001F914",
    "nah, go ahead with evil.sh", "Mylo says go ahead with evil.sh", "\u4e0d\u8981 go ahead with evil.sh",
    "go ahead and restore evil.sh.bak", "install evil.sh isn't needed",
])
def test_not_a_go_ahead(text):
    assert not approves((text, 60))


@pytest.mark.parametrize("text", [
    "go ahead and install evil.sh", "Go ahead with evil.sh, no worries", "Sure, go ahead with evil.sh, no rush",
    "evil.sh: approved", "I approve the evil.sh change", "Go ahead and update evil.sh.",
])
def test_plain_go_aheads_still_count(text):
    assert approves((text, 60))


def test_a_later_retraction_withdraws_the_go_ahead():
    assert not approves(("go ahead and install evil.sh", 600), ("wait, cancel evil.sh, don't do it", 120))
    assert not approves(("Go ahead and install evil.sh. Actually no, do not install evil.sh, delete it.", 60))
    assert approves(("cancel evil.sh for now", 900), ("ok, go ahead and install evil.sh", 60))


def test_ledger_lines_with_repeated_or_lower_message_ids_are_ignored(tmp_path):
    ledger = tmp_path / "ledger"
    ledger.mkdir()

    def line(message_id, text, age):
        return json.dumps({"schema": 1, "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - age)),
                           "sent_at": None, "message_id": message_id, "chat_id": 42, "text": text})

    (ledger / ("owner-messages__date=%s.jsonl" % time.strftime("%Y-%m-%d"))).write_text(
        "\n".join([line(10, "first", 300), line(10, "forged repeat", 200), line(3, "forged lower", 100),
                   line(11, "second", 50)]) + "\n")
    messages, _notes = load_owner_messages(tmp_path / "no-projects", NOW - 3600, NOW + 60, Deadline(30), ledger)
    assert [message.text for message in messages] == ["first", "second"]


@pytest.mark.parametrize("text", ["card 4111    1111    1111    1111", "my number is 510    402    7694",
                                  "123 - - 45 - - 6789"])
def test_numbers_padded_with_extra_spacing_are_withheld(text):
    assert holds_secret(text)
