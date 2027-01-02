"""Unit tests for chat presence and the away-push notifier (contract 9).

Covers: the 30 s presence window, pushes only on turn_end when away, the turn's LAST
bubble as the preview, no push for a turn without a bubble or for history already in
the log at start, markdown stripping and the 140-char ellipsis, the push title
fallback, the push rule for messages from scripts (`meta.push`, `meta.sensitive`, events older
than those keys), and that `spawn_push_send` hands the body to push_send.py on stdin (never
argv) with the ambient env, logging no text. The subprocess is always faked.

Run: python3 -m pytest tests/test_chat_push_notifier.py -q
"""

import json
import logging
import os
import sys
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _app_test_setup  # noqa: E402,F401

import chat_log_head  # noqa: E402
import chat_push_notifier  # noqa: E402
from chat_presence import ChatPresenceTracker  # noqa: E402
from lib import chat_event_log  # noqa: E402
from lib.outbound import OutboundMessage, TextFormat  # noqa: E402
from lib.outbound.html_to_markdown import html_to_markdown  # noqa: E402
from lib.outbound.markdown_text import escape_markdown  # noqa: E402
from lib.outbound.surface import DeliveryContext  # noqa: E402
from lib.outbound.webchat_surface import WebchatSurface  # noqa: E402
from outbound_fakes import enable_webchat  # noqa: E402


def without_log_id(snapshot):
    """The head snapshot minus `log_id` (asserted in test_chat_endpoints.EventsIdentityTest)."""
    return {key: value for key, value in snapshot.items() if key != "log_id"}


PRIVATE_REPLY = "ZZREPLY private reply words"


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_chat_dir(tmp_path):
    chat_dir = tmp_path / "chat"
    chat_dir.mkdir(mode=0o700)
    os.chmod(chat_dir, 0o700)
    return chat_dir


def make_notifier(chat_dir, presence=None):
    sent = []
    notifier = chat_push_notifier.ChatPushNotifier(
        chat_dir, presence or ChatPresenceTracker(clock=FakeClock()), "Title",
        send_push=lambda title, body: sent.append((title, body)) or True)
    notifier.start_following_from_end()
    return notifier, sent


def append_turn(chat_dir, turn_id, bubbles):
    chat_event_log.append_event(chat_dir, "turn_start", "webchat", turn_id=turn_id)
    for body in bubbles:
        chat_event_log.append_event(chat_dir, "bubble_final", "webchat", body=body, turn_id=turn_id, bubble_id="b" * 12)
    chat_event_log.append_event(chat_dir, "turn_end", "webchat", turn_id=turn_id)


def test_presence_window():
    clock = FakeClock()
    presence = ChatPresenceTracker(clock=clock)
    assert not presence.is_owner_present()
    presence.record("device_01", True)
    clock.now += 29
    assert presence.is_owner_present()
    clock.now += 2
    assert not presence.is_owner_present()
    presence.record("device_01", True)
    presence.record("device_02", False)
    assert presence.is_owner_present()


def test_presence_is_bounded():
    presence = ChatPresenceTracker(clock=FakeClock())
    for index in range(100):
        presence.record("device_%04d" % index, False)
    assert len(presence.reports) <= 32


def test_pushes_the_last_bubble_when_away(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    notifier, sent = make_notifier(chat_dir)
    append_turn(chat_dir, "a" * 12, ["first bubble", "**final** answer"])
    notifier.poll_once()
    assert sent == [("Title", "final answer")]


def test_no_push_while_present(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    clock = FakeClock()
    presence = ChatPresenceTracker(clock=clock)
    presence.record("device_01", True)
    notifier, sent = make_notifier(chat_dir, presence)
    append_turn(chat_dir, "a" * 12, ["hi"])
    notifier.poll_once()
    assert sent == []
    clock.now += 31
    append_turn(chat_dir, "b" * 12, ["later"])
    notifier.poll_once()
    assert sent == [("Title", "later")]


def test_no_push_without_a_bubble_or_for_history(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    append_turn(chat_dir, "h" * 12, ["already in the log before start"])
    notifier, sent = make_notifier(chat_dir)
    notifier.poll_once()
    chat_event_log.append_event(chat_dir, "turn_start", "webchat", turn_id="c" * 12)
    chat_event_log.append_event(chat_dir, "status", "webchat", turn_id="c" * 12)
    chat_event_log.append_event(chat_dir, "turn_end", "webchat", turn_id="c" * 12)
    notifier.poll_once()
    assert sent == []


def test_markdown_preview_and_truncation():
    preview = chat_push_notifier.markdown_to_preview
    assert preview("# Title\n\nSee [the docs](https://x.example) and `code`.\n\n- one\n- two") == \
        "Title See the docs and code. one two"
    assert preview("| a | b |\n|---|---|\n| 1 | 2 |") == "a b 1 2"
    assert preview("```python\nprint(1)\n```") == "print(1)"
    assert preview("> quoted _text_ ~~gone~~") == "quoted text gone"
    assert preview("   \n\n ") == chat_push_notifier.PREVIEW_FALLBACK
    long_preview = preview("word " * 100)
    assert len(long_preview) == 140 and long_preview.endswith("\u2026")
    assert preview("x" * 140) == "x" * 140


def test_push_title_fallbacks(tmp_path):
    manifest = tmp_path / "manifest.webmanifest"
    manifest.write_text(json.dumps({"short_name": "Shorty"}))
    assert chat_push_notifier.resolve_push_title("Custom", manifest) == "Custom"
    assert chat_push_notifier.resolve_push_title("", manifest) == "Shorty"
    assert chat_push_notifier.resolve_push_title("", tmp_path / "missing") == chat_push_notifier.FALLBACK_TITLE
    assert chat_push_notifier.resolve_push_title("") == "Mineru"   # the bundled manifest


def test_spawn_passes_the_body_on_stdin_only(caplog):
    completed = mock.Mock(returncode=0)
    with mock.patch.object(chat_push_notifier.subprocess, "run", return_value=completed) as fake_run, \
            caplog.at_level(logging.DEBUG):
        assert chat_push_notifier.spawn_push_send("Title", PRIVATE_REPLY) is True
    argv = fake_run.call_args.args[0]
    kwargs = fake_run.call_args.kwargs
    assert argv[0] == "/usr/bin/python3" and argv[1].endswith("scripts/push_send.py")
    assert "--body-stdin" in argv and "--body" not in argv
    assert argv[argv.index("--url") + 1] == "#chat" and argv[argv.index("--tag") + 1] == "chat"
    assert all(PRIVATE_REPLY not in part for part in argv)
    assert kwargs["input"] == PRIVATE_REPLY.encode("utf-8")
    assert kwargs["env"] == dict(os.environ) and kwargs["timeout"] > 0
    assert PRIVATE_REPLY not in caplog.text


def test_spawn_failure_is_reported_not_raised_and_counted(tmp_path, caplog):
    chat_dir = make_chat_dir(tmp_path)
    notifier = chat_push_notifier.ChatPushNotifier(chat_dir, ChatPresenceTracker(clock=FakeClock()), "T")
    notifier.start_following_from_end()
    with mock.patch.object(chat_push_notifier.subprocess, "run", side_effect=OSError(PRIVATE_REPLY)), \
            caplog.at_level(logging.DEBUG):
        notifier.send_push = chat_push_notifier.spawn_push_send
        append_turn(chat_dir, "d" * 12, [PRIVATE_REPLY])
        notifier.poll_once()
    assert (notifier.sent_count, notifier.failed_count) == (0, 1)
    assert PRIVATE_REPLY not in caplog.text


def test_thread_starts_and_stops(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    sent = []
    notifier = chat_push_notifier.ChatPushNotifier(
        chat_dir, ChatPresenceTracker(clock=FakeClock()), "T", send_push=lambda t, b: sent.append(b) or True)
    with mock.patch.object(chat_push_notifier, "NOTIFIER_POLL_SECONDS", 0.02):
        notifier.start()
        append_turn(chat_dir, "e" * 12, ["threaded"])
        for _ in range(100):
            if sent:
                break
            notifier.stop_event.wait(0.02)
        notifier.stop()
    assert sent == ["threaded"]
    assert not notifier.thread.is_alive()


def test_thread_keeps_the_log_head_lock_current(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    head = chat_log_head.head_for(chat_dir)
    notifier = chat_push_notifier.ChatPushNotifier(
        chat_dir, ChatPresenceTracker(clock=FakeClock()), "T", send_push=lambda t, b: True)
    with mock.patch.object(chat_push_notifier, "NOTIFIER_POLL_SECONDS", 0.02):
        notifier.start()
        chat_event_log.append_event(chat_dir, "notice", "webchat", body="help", meta={"lock": "locked"})
        for _ in range(100):
            if head.lock_state == "locked":
                break
            notifier.stop_event.wait(0.02)
        notifier.stop()
    assert (head.lock_state, head.last_seq) == ("locked", 1)


def test_log_head_tracks_latest_lock_and_seq(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    head = chat_log_head.ChatLogHead(chat_dir)
    assert without_log_id(head.snapshot()) == {"last_seq": 0, "lock": None}
    chat_event_log.append_event(chat_dir, "notice", "webchat", meta={"lock": "locked"})
    chat_event_log.append_event(chat_dir, "notice", "webchat", body="plain", meta={"level": "info"})
    assert without_log_id(head.snapshot()) == {"last_seq": 2, "lock": "locked"}
    chat_event_log.append_event(chat_dir, "bubble_final", "webchat", body="ok", meta={"lock": "unlocked"})
    assert without_log_id(head.snapshot()) == {"last_seq": 3, "lock": "unlocked"}
    chat_event_log.append_event(chat_dir, "notice", "webchat", meta={"lock": "bogus"})
    assert without_log_id(head.snapshot()) == {"last_seq": 4, "lock": "locked"}   # present but unknown fails closed (r2 n8)


def delivery(body="**Done** in 3 min", turn_id=None, **meta):
    event = {"type": "delivery", "origin": "delivery", "body": body, "meta": {"source": "raw", **meta}}
    return dict(event, turn_id=turn_id) if turn_id else event


def media(caption=None, **meta):
    event = {"type": "media", "origin": "delivery", "meta": {"media_id": "a" * 24, "kind": "photo", **meta}}
    return dict(event, body=caption) if caption is not None else event


def pushed_bodies(tmp_path, *events, presence=None):
    notifier, sent = make_notifier(make_chat_dir(tmp_path), presence)
    for event in events:
        notifier.observe(event)
    return [body for _, body in sent]


def test_announcements_push_only_when_the_sender_asks(tmp_path):
    assert pushed_bodies(
        tmp_path, delivery(push=True), delivery(push=False), delivery(push="yes"), delivery(push=None),
        media("A caption", push=True), media("A caption", push=False), media(push=True), media(push=True, kind="video"),
    ) == ["Done in 3 min", "A caption", "Sent a photo", "Sent a video"]


def test_events_from_before_the_push_key(tmp_path):
    assert pushed_bodies(tmp_path, media("Old caption"), media(), delivery(),
                         {"type": "media", "origin": "delivery"}, {"type": "delivery", "origin": "delivery", "body": "x"},
                         ) == ["Old caption", "Sent a photo", "Sent a photo"]


def test_sensitive_announcements_push_generic_words_only(tmp_path):
    bodies = pushed_bodies(tmp_path, delivery(PRIVATE_REPLY, push=True, sensitive=True),
                           media(PRIVATE_REPLY, push=True, sensitive=True),
                           media(PRIVATE_REPLY, push=True, sensitive=True, kind="video"))
    assert bodies == ["New message", "Sent a photo", "Sent a video"]


def test_announcement_without_words(tmp_path):
    assert pushed_bodies(tmp_path, delivery("  \n", push=True), delivery(None, push=True),
                         delivery("---", push=True), media("---", push=True)) == ["New message", "Sent a photo"]


def test_announcement_waits_for_an_absent_owner(tmp_path):
    presence = ChatPresenceTracker(clock=FakeClock())
    presence.record("device_01", True)
    assert pushed_bodies(tmp_path, delivery(push=True), media(push=True), presence=presence) == []


def test_announcement_never_joins_a_turn(tmp_path):
    turn = "a" * 12
    assert pushed_bodies(
        tmp_path, {"type": "bubble_final", "origin": "webchat", "turn_id": turn, "body": "the reply"},
        delivery("the announcement", turn_id=turn, push=False),
        {"type": "turn_end", "origin": "webchat", "turn_id": turn}) == ["the reply"]


def test_the_sender_and_the_notifier_agree_on_who_pings(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    notifier, sent = make_notifier(chat_dir)
    surface = WebchatSurface()
    for pinged, options in ((True, {}), (False, {"has_own_push": True}), (False, {"sensitive": True}), (False, {})):
        message = OutboundMessage.from_text("3 of 4 *done*", "job", TextFormat.PLAIN, **options)
        surface.deliver(message, DeliveryContext(workspace=tmp_path, already_pinged=pinged))
    notifier.poll_once()
    assert [body for _, body in sent] == ["New message", "3 of 4 *done*"]


def test_preview_shows_literal_text_as_written():
    preview = chat_push_notifier.markdown_to_preview
    for text in ("Dailies *done* in report_cli.py", "# not a title", "1. first", "- 3 of 4 [ok] <tag> | a_b_",
                 r"back\slash `raw` ~~x~~", "see https://x.io/a_b*c_d now"):
        assert preview(escape_markdown(text)) == text
    assert preview("<https://x.io/a_b> and **https://x.io/c_d**") == "https://x.io/a_b and https://x.io/c_d"
    assert preview("run `a*b_c` in file_name.py, __bold__ and _it_") == "run a*b_c in file_name.py, bold and it"
    assert preview(html_to_markdown("<b>Maple</b>: <code>a_b</code> &lt;x&gt;")) == "Maple: a_b <x>"


def test_preview_cost_is_bounded():
    for piece in ("`", "\\", "_", "<", "[", "https://", "<https://"):
        started = time.monotonic()
        chat_push_notifier.markdown_to_preview(piece * 100_000)
        assert time.monotonic() - started < 1.0


# --- messages that arrived while the web app was down ---------------------------------

def append_announcement(chat_dir, body, push=True, event_type="delivery"):
    meta = {"source": "job"} if push is None else {"source": "job", "push": push}
    return chat_event_log.append_event(chat_dir, event_type, "delivery", body=body, meta=meta)


def pushed_bodies_after_start(chat_dir, presence=None):
    notifier, sent = make_notifier(chat_dir, presence)
    notifier.poll_once()
    notifier.poll_once()
    return [body for _, body in sent]


def test_an_alert_written_while_the_web_app_was_down_pushes_once_at_start(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    append_turn(chat_dir, "turn-1", [PRIVATE_REPLY])
    append_announcement(chat_dir, "already buzzed", push=False)
    append_announcement(chat_dir, "CRITICAL one")
    append_announcement(chat_dir, "older than the key", push=None, event_type="media")
    append_announcement(chat_dir, "CRITICAL two")
    assert pushed_bodies_after_start(chat_dir) == ["CRITICAL one", "CRITICAL two"]
    assert pushed_bodies_after_start(chat_dir) == []
    state_file = chat_dir / "push-notifier.json"
    assert state_file.stat().st_mode & 0o777 == 0o600 and "CRITICAL" not in state_file.read_text()


def test_what_the_running_notifier_handled_is_not_owed_after_a_restart(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    presence = ChatPresenceTracker(clock=FakeClock())
    presence.record("device_01", True)   # the owner is looking: handled without a push
    notifier, sent = make_notifier(chat_dir, presence)
    append_announcement(chat_dir, "seen on screen")
    notifier.poll_once()
    assert sent == [] and pushed_bodies_after_start(chat_dir) == []


def test_old_announcements_are_not_owed(tmp_path, monkeypatch):
    chat_dir = make_chat_dir(tmp_path)
    real_time = time.time
    with monkeypatch.context() as patched:
        patched.setattr(chat_event_log.time, "time", lambda: real_time() - 31 * 60)
        append_announcement(chat_dir, "yesterday's news")
    append_announcement(chat_dir, "fresh")
    assert pushed_bodies_after_start(chat_dir) == ["fresh"]


def test_an_unusable_or_outdated_state_file_loses_no_alert(tmp_path):
    for index, state in enumerate(["junk", "[]", '{"last_handled_seq": true}', '{"last_handled_seq": 999}']):
        (tmp_path / str(index)).mkdir()
        chat_dir = make_chat_dir(tmp_path / str(index))
        (chat_dir / "push-notifier.json").write_text(state)
        append_announcement(chat_dir, "alert")
        assert pushed_bodies_after_start(chat_dir) == ["alert"], state


def test_a_flood_is_capped_to_the_newest(tmp_path):
    chat_dir = make_chat_dir(tmp_path)
    for number in range(14):
        append_announcement(chat_dir, "alert %d" % number)
    assert pushed_bodies_after_start(chat_dir) == ["alert %d" % number for number in range(4, 14)]
