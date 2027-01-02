"""Who rang the phone: partly delivered Telegram messages, and urgent senders when Telegram failed."""

import logging
from types import SimpleNamespace

import pytest

from lib.outbound import MediaKind, OutboundMessage, OutcomeStatus, deliver
from outbound_fakes import chat_events, enable_webchat, fake_outbound_environment
from outbound_request_capture import DELIVER_SCRIPT, PNG_BYTES, run_deliver_output
from test_chat_media_helpers import make_png
from test_outbound_migrated_senders import SCRIPTS  # noqa: F401  (puts scripts/ on sys.path)

from health_watchdog import __main__ as watchdog_main
from health_watchdog import alerting
from health_watchdog.subprocess_deadline import CommandOutcome
from recovery_doctor import delivery as doctor_delivery

NOT_PINGED = "Phone not pinged: telegram\n"


def test_a_later_chunk_that_fails_does_not_ping_twice(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    with fake_outbound_environment(tmp_path, statuses=[200, 400]) as bot_api:
        result = deliver(OutboundMessage.from_text("word " * 1500, "raw"))
    assert len(bot_api.requests) == 2 and result.status_of("telegram") is OutcomeStatus.FAILED
    assert chat_events(chat_dir)[0]["meta"]["push"] is False
    assert result.surfaces_to_retry_for_a_ping == []


def test_a_caption_follow_up_that_fails_does_not_ping_twice(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    (tmp_path / "p.png").write_bytes(make_png())
    with fake_outbound_environment(tmp_path, statuses=[200, 400]):
        result = deliver(OutboundMessage.from_media(tmp_path / "p.png", MediaKind.PHOTO, "photo", "c" * 1800))
    assert result.status_of("telegram") is OutcomeStatus.FAILED
    assert chat_events(chat_dir)[0]["meta"]["push"] is False


def test_a_first_request_that_fails_still_asks_for_a_push(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    with fake_outbound_environment(tmp_path, statuses=[400]):
        result = deliver(OutboundMessage.from_text("word " * 1500, "raw"))
    assert chat_events(chat_dir)[0]["meta"]["push"] is True
    assert result.surfaces_to_retry_for_a_ping == ["telegram"]


@pytest.mark.parametrize("config", ['{"surfaces": {"telegram": false}}', '{"sources": {"raw": {"telegram": false}}}'])
def test_telegram_switched_off_is_not_a_missed_ping(tmp_path, config):
    enable_webchat(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "outbound.json").write_text(config)
    assert "not pinged" not in run_deliver_output(DELIVER_SCRIPT, ["--raw", "x"], tmp_path)["stdout"]


def test_again_on_reaches_one_surface_and_not_the_session(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    run = run_deliver_output(DELIVER_SCRIPT, ["--source", "job", "--again-on", "telegram", "--raw", "x"], tmp_path)
    assert run["exit_code"] == 0 and len(run["requests"]) == 1
    assert chat_events(chat_dir) == [] and not (tmp_path / "inject").exists()


@pytest.mark.parametrize("argv", [["--again-on", "pager", "--raw", "x"], ["--again-on", "telegram", "file.md"],
                                  ["--again-on", "--raw", "x"]])
def test_again_on_refuses_what_it_cannot_do(tmp_path, argv):
    run = run_deliver_output(DELIVER_SCRIPT, argv, tmp_path)
    assert run["exit_code"] == 1 and run["requests"] == []


def doctor_line(tmp_path, statuses_per_attempt):
    """Run the doctor's send through the real command line; returns (result, attempts' argv)."""
    attempts = []

    def run(argv, deadline):
        outcome = run_deliver_output(DELIVER_SCRIPT, argv[2:], tmp_path, statuses=statuses_per_attempt[len(attempts)])
        attempts.append(argv[2:])
        return CommandOutcome(argv, "ok", outcome["exit_code"], stdout=outcome["stdout"])
    settings = SimpleNamespace(home=DELIVER_SCRIPT.parent.parent)
    return doctor_delivery.send_telegram_line(settings, "Mac restarted", run=run, sleep=lambda seconds: None), attempts


def test_the_doctor_keeps_trying_telegram_without_a_second_web_copy(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    delivered, attempts = doctor_line(tmp_path, [[500], [500], [200]])
    assert delivered and len(attempts) == 3 and attempts[1][2:4] == ["--again-on", "telegram"]
    assert len(chat_events(chat_dir)) == 1
    assert len(list((tmp_path / "inject").iterdir())) == 1


def test_the_doctor_counts_the_web_copy_when_telegram_never_works(tmp_path):
    enable_webchat(tmp_path)
    assert doctor_line(tmp_path, [[500], [500], [500]])[0] is True


def test_the_doctor_stops_after_one_good_send(tmp_path):
    enable_webchat(tmp_path)
    assert len(doctor_line(tmp_path, [[200]])[1]) == 1


@pytest.mark.parametrize("outcome,notified", [
    (CommandOutcome([], "ok", 0, stdout="Delivered 1 chars via Telegram\n"), 0),
    (CommandOutcome([], "ok", 0, stdout="Delivered 1 chars via the web chat\n" + NOT_PINGED), 1),
    (CommandOutcome([], "ok", 1), 1),
    (CommandOutcome([], "timeout"), 1),
])
def test_the_health_watchdog_notifies_on_screen_when_no_phone_rang(monkeypatch, outcome, notified):
    shown = []
    monkeypatch.setattr(watchdog_main, "DRY_RUN", False)
    monkeypatch.setattr(alerting, "send_alert", lambda message: outcome)
    monkeypatch.setattr(alerting, "notify_macos", lambda message: shown.append(message) or CommandOutcome([], "ok", 0))
    logging.getLogger("health_watchdog").addHandler(logging.NullHandler())
    watchdog_main.deliver("tccd stuck")
    assert len(shown) == notified


# --- what may be uploaded -----------------------------------------------------------

def test_a_file_that_is_no_image_never_leaves_the_machine(tmp_path, capsys):
    enable_webchat(tmp_path)
    (tmp_path / "private.txt").write_text("private words")
    (tmp_path / "p.png").symlink_to(tmp_path / "private.txt")
    with fake_outbound_environment(tmp_path) as bot_api:
        assert not deliver(OutboundMessage.from_media(tmp_path / "p.png", MediaKind.PHOTO, "photo")).succeeded
    assert bot_api.requests == []
    assert "telegram failed: the media file is not an image or a video" in capsys.readouterr().err


def test_a_link_to_a_photo_reaches_both_surfaces(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    (tmp_path / "real.png").write_bytes(make_png())
    (tmp_path / "link.png").symlink_to(tmp_path / "real.png")
    with fake_outbound_environment(tmp_path) as bot_api:
        result = deliver(OutboundMessage.from_media(tmp_path / "link.png", MediaKind.PHOTO, "photo"))
    assert result.delivered_surfaces == ["telegram", "webchat"]
    assert 'filename="link.png"' in bot_api.requests[0]["body"]
    assert chat_events(chat_dir)[0]["type"] == "media"


@pytest.mark.parametrize("head", [PNG_BYTES, b"\xff\xd8\xff\xe0", b"GIF89a", b"RIFF0000WEBP", b"\0\0\0\x18ftypheic",
                                  b"\0\0\0\x18ftypmp42", b"\x1a\x45\xdf\xa3"])
def test_known_media_heads_pass(head):
    from lib.outbound.telegram_api import starts_like_media
    assert starts_like_media(head) and not starts_like_media(b"x" + head)


def test_an_unreadable_keychain_counts_as_a_missed_ping(tmp_path, monkeypatch):
    enable_webchat(tmp_path)
    with fake_outbound_environment(tmp_path):
        monkeypatch.setattr("lib.outbound.telegram_credentials.keychain_get", lambda *args, **kwargs: None)
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
        result = deliver(OutboundMessage.from_text("x", "raw"))
    assert result.status_of("telegram") is OutcomeStatus.UNAVAILABLE
    assert result.surfaces_to_retry_for_a_ping == ["telegram"]


def test_a_web_chat_this_install_does_not_use_is_not_a_missed_ping(tmp_path):
    with fake_outbound_environment(tmp_path, statuses=[200]):
        result = deliver(OutboundMessage.from_text("x", "raw"))
    assert result.status_of("webchat") is OutcomeStatus.UNAVAILABLE
    assert result.surfaces_to_retry_for_a_ping == []
