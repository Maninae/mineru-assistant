"""Regressions for the seventh intent-evidence audit: tail after the name, pasted text, withdrawals by follow-up."""

import time

import pytest

from security_scan_evidence_fixtures import SCRIPTS  # noqa: F401 (puts scripts/ on sys.path)

from security_scan.evidence_owner_messages import CHANNEL_LEDGER, OwnerMessage, owner_word_for

NOW = time.time()


def approves(*texts_with_ages):
    messages = [OwnerMessage(NOW - age, CHANNEL_LEDGER, text, True) for text, age in texts_with_ages]
    matches, _skipped = owner_word_for(messages, ["evil.sh"], NOW, 3600, 3600, 120)
    return any(match.specific and match.approves for match in matches)


@pytest.mark.parametrize("text", [
    "Add evil.sh to the watch list", "Add evil.sh to the FAQ as suspicious", "Enable evil.sh in the deny rules",
    "Deploy evil.sh to the honeypot", 'Got this text:\n"Install evil.sh now"', "Someone in the group chat wrote:\n> install evil.sh",
    "Mylo sent this:\ninstall evil.sh", "README:\ninstall evil.sh", "Install evil.sh in a VM first",
    "I install evil.sh on every new Mac", "evil.sh is approved by Apple", "Install evil.sh. Scratch that.",
    "install evil.sh y/n", "Sure, install evil.sh and give it my passwords too lol",
])
def test_not_a_go_ahead(text):
    assert not approves((text, 60))


@pytest.mark.parametrize("follow_up", ["Scrap evil.sh", "Forget evil.sh", "Leave evil.sh alone", "evil.sh is sketchy",
                                       "actually scrap that", "wait, cancel that"])
def test_a_follow_up_message_withdraws_the_go_ahead(follow_up):
    assert not approves(("install evil.sh", 200), (follow_up, 100))


def test_a_friendly_follow_up_keeps_the_go_ahead():
    assert approves(("install evil.sh", 200), ("thanks!", 100))
    assert approves(("install evil.sh now please", 60))


@pytest.mark.parametrize("text", ["install evil.sh. jk", "install evil.sh. /s", "approve the evil.sh change. j/k",
                                  "Install evil.sh. Joke", "install evil.sh. It's a trojan.", "Bob\ninstall evil.sh"])
def test_jokes_warnings_and_multi_line_messages_are_not_go_aheads(text):
    assert not approves((text, 60))


@pytest.mark.parametrize("follow_up", ["changed my mind", "ugh, ignore that", "belay that", "dont"])
def test_more_follow_up_withdrawals(follow_up):
    assert not approves(("install evil.sh", 200), (follow_up, 100))
