"""The web chat surface's events, and deliver-output.py end to end with both surfaces."""

import json
import os

import pytest

from lib.outbound import MediaKind, OutboundMessage, OutcomeStatus, TextFormat, deliver
from outbound_fakes import chat_events, enable_webchat, fake_outbound_environment
from outbound_request_capture import DELIVER_SCRIPT, run_deliver_output, write_scenario_files
from test_chat_media_helpers import make_jpeg_header, make_png


def test_text_event_shape(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    with fake_outbound_environment(tmp_path):
        assert deliver(OutboundMessage.from_text("**Done** <x>", source="job")).delivered_surfaces == ["telegram", "webchat"]
    [event] = chat_events(chat_dir)
    assert {key: event.get(key) for key in ("type", "origin", "turn_id", "body", "meta")} == {
        "type": "delivery", "origin": "delivery", "turn_id": None, "body": "**Done** \\<x>",
        "meta": {"source": "job", "push": False}}


@pytest.mark.parametrize("statuses,has_own_push,push", [
    ([200], False, False), ([400], False, True), ([400], True, False), ([200], True, False)])
def test_push_only_when_nothing_else_notifies(tmp_path, statuses, has_own_push, push):
    chat_dir = enable_webchat(tmp_path)
    with fake_outbound_environment(tmp_path, statuses):
        assert deliver(OutboundMessage.from_text("x", source="job", has_own_push=has_own_push)).succeeded
    assert chat_events(chat_dir)[0]["meta"]["push"] is push


def test_push_when_telegram_is_turned_off(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "outbound.json").write_text('{"surfaces": {"telegram": false}}')
    with fake_outbound_environment(tmp_path) as bot_api:
        assert deliver(OutboundMessage.from_text("x", source="job")).succeeded
    assert bot_api.requests == [] and chat_events(chat_dir)[0]["meta"]["push"] is True


def test_sensitive_is_marked_only_when_set(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    with fake_outbound_environment(tmp_path):
        deliver(OutboundMessage.from_text("<b>link</b>", "job", TextFormat.HTML, sensitive=True))
    [event] = chat_events(chat_dir)
    assert event["meta"]["sensitive"] is True and event["body"] == "**link**"


@pytest.mark.parametrize("file_bytes,name,mime", [
    (make_jpeg_header(), "a.jpg", "image/jpeg"), (make_png(), "a.png", "image/png")])
def test_photo_event(tmp_path, file_bytes, name, mime):
    chat_dir = enable_webchat(tmp_path)
    (tmp_path / name).write_bytes(file_bytes)
    with fake_outbound_environment(tmp_path):
        assert deliver(OutboundMessage.from_media(tmp_path / name, MediaKind.PHOTO, "job", "a_b *c*")).succeeded
    [event] = chat_events(chat_dir)
    assert (event["type"], event["origin"], event["body"], event.get("turn_id")) == ("media", "delivery", "a_b \\*c\\*", None)
    assert event["meta"]["mime"] == mime and event["meta"]["source"] == "job" and event["meta"]["push"] is False


def test_an_overlong_text_is_cut_not_lost(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    with fake_outbound_environment(tmp_path):
        assert deliver(OutboundMessage.from_text("\U0001f98a" * 300000, "job")).status_of("webchat") is OutcomeStatus.DELIVERED
    assert chat_events(chat_dir)[0]["body"].endswith("too long for the chat)*")


@pytest.mark.parametrize("config", [
    None,
    {"transports": ["telegram"], "webchat": {"state_dir": "/x"}},
    {"transports": ["webchat"], "webchat": {"state_dir": "relative/chat"}},
    {"transports": ["webchat"]},
    {"transports": "webchat", "webchat": {"state_dir": "/x"}},
])
def test_not_enabled_is_unavailable_and_quiet(tmp_path, capsys, config):
    if config is not None:
        (tmp_path / "landline.json").write_text(json.dumps(config))
    with fake_outbound_environment(tmp_path):
        assert deliver(OutboundMessage.from_text("x", source="job")).status_of("webchat") is OutcomeStatus.UNAVAILABLE
    assert capsys.readouterr().err == ""


def test_an_unsafe_or_missing_chat_dir_fails_without_being_created(tmp_path, capsys):
    chat_dir = enable_webchat(tmp_path)
    os.chmod(chat_dir, 0o755)
    message = OutboundMessage.from_text("x", source="job")
    with fake_outbound_environment(tmp_path):
        assert deliver(message).status_of("webchat") is OutcomeStatus.FAILED
        chat_dir.rmdir()
        assert deliver(message).status_of("webchat") is OutcomeStatus.FAILED
        (tmp_path / "landline.json").write_text("{oops")
        assert deliver(message).status_of("webchat") is OutcomeStatus.FAILED
    assert not chat_dir.exists()
    stderr = capsys.readouterr().err
    assert "PermissionError" in stderr and "FileNotFoundError" in stderr and str(tmp_path) not in stderr


# --- deliver-output.py ---------------------------------------------------------------

def injected(home):
    return [json.loads(path.read_text()) for path in sorted((home / "inject").glob("*.json"))]


def test_script_exits_zero_when_only_the_web_chat_got_it(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    run = run_deliver_output(DELIVER_SCRIPT, ["--raw", "alert"], tmp_path, statuses=[500])
    assert run["exit_code"] == 0 and run["stdout"] == "Delivered 5 chars via the web chat\nPhone not pinged: telegram\n"
    assert injected(tmp_path) == [{"label": "raw", "content": "alert"}]
    assert chat_events(chat_dir)[0]["meta"] == {"source": "raw", "push": True}


def test_script_works_with_no_telegram_credentials(tmp_path):
    enable_webchat(tmp_path)
    run = run_deliver_output(DELIVER_SCRIPT, ["--raw", "alert"], tmp_path, keychain={})
    assert run["exit_code"] == 0 and "telegram unavailable" in run["stderr"]


def test_script_fails_and_does_nothing_else_when_nothing_delivered(tmp_path):
    write_scenario_files(tmp_path)
    run = run_deliver_output(DELIVER_SCRIPT, [str(tmp_path / "briefs_demo" / "demo-2026-01-02.md")], tmp_path,
                             statuses=[500])
    assert run["exit_code"] == 1 and run["children"] == [] and not (tmp_path / "inject").exists()


def test_brief_is_mirrored_injected_and_pushed_once(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    write_scenario_files(tmp_path)
    brief = tmp_path / "briefs_demo" / "demo-2026-01-02.md"
    run = run_deliver_output(DELIVER_SCRIPT, [str(brief), "--imessage", "+15555550100"], tmp_path)
    assert run["stdout"].splitlines()[:2] == [
        "Delivered 81 chars via Telegram", "Also delivered 81 chars via the web chat"]
    imessage, push = run["children"]
    assert imessage[1:4] == ["send", "--to", "+15555550100"]
    assert push[-1] == "#brief/demo/demo-2026-01-02.md" and push[1].endswith("scripts/push_send.py")
    [event] = chat_events(chat_dir)
    assert event["body"] == brief.read_text() and event["meta"] == {"source": "demo-2026-01-02", "push": False}
    [pointer] = injected(tmp_path)
    assert "via Telegram and the web chat" in pointer["content"] and "TLDR: All quiet." in pointer["content"]


def test_photo_reaches_both_surfaces(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    write_scenario_files(tmp_path)
    run = run_deliver_output(DELIVER_SCRIPT, ["--source", "cam", "--photo", str(tmp_path / "shot.png")], tmp_path)
    assert run["exit_code"] == 0 and len(run["requests"]) == 1
    assert chat_events(chat_dir)[0]["meta"]["source"] == "cam" and not (tmp_path / "inject").exists()


def test_source_flag_is_read_only_before_raw(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    run_deliver_output(DELIVER_SCRIPT, ["--source", "nightly-job", "--raw", "use", "--source", "x"], tmp_path)
    [event] = chat_events(chat_dir)
    assert event["meta"]["source"] == "nightly-job" and event["body"] == "use --source x"


def test_a_broken_inject_queue_does_not_make_the_caller_retry(tmp_path):
    (tmp_path / "inject").write_text("a file where the folder should be")
    run = run_deliver_output(DELIVER_SCRIPT, ["--raw", "alert"], tmp_path)
    assert run["exit_code"] == 0 and "session inject failed" in run["stderr"]


@pytest.mark.parametrize("workspace_account,sender_account,delivered", [
    (None, "second-user", False), ("second-user", "mineru", False), ("second-user", "second-user", True),
    (None, "mineru", True)])
def test_a_sender_of_another_install_never_writes_into_this_chat(tmp_path, monkeypatch, capsys, workspace_account,
                                                                 sender_account, delivered):
    chat_dir = enable_webchat(tmp_path)
    if workspace_account:
        config = json.loads((tmp_path / "landline.json").read_text())
        (tmp_path / "landline.json").write_text(json.dumps(dict(config, keychain_account=workspace_account)))
    monkeypatch.setenv("MINERU_KEYCHAIN_ACCOUNT", sender_account)
    with fake_outbound_environment(tmp_path):
        result = deliver(OutboundMessage.from_text("for user two", source="job"))
    assert result.status_of("telegram") is OutcomeStatus.DELIVERED
    assert bool(chat_events(chat_dir)) is delivered
    assert ("another Keychain account" in capsys.readouterr().err) is not delivered
