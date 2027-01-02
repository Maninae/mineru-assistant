"""The older senders, now on `lib/outbound`: both surfaces get the message, Telegram's bytes stay.

The golden requests were recorded from each sender's own request code before it moved.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from outbound_fakes import chat_events, enable_webchat, fake_outbound_environment
from outbound_request_capture import GOLDEN_PATH, PNG_BYTES, REPO_ROOT, run_deliver_output
from test_chat_media_helpers import make_mp4, make_png

SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
from secret_command import cli, notify, telegram_notice  # noqa: E402

FIXTURES = GOLDEN_PATH.parent
LINK = "https://box.example-tailnet.ts.net:8443/secret#-" + "aB3_" * 10 + "x_"


def load_script(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), str(SCRIPTS / (name + ".py")))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def golden_photo_request(source):
    """The recorded request; urllib adds the spelled-out Content-Length on the wire either way."""
    request = json.loads((FIXTURES / "telegram_photo_sender_requests.json").read_text())[source]
    request["headers"] = json.dumps([pair for pair in json.loads(request["headers"]) if pair[0] != "content-length"])
    return request


@pytest.fixture
def exercise_job(tmp_path, monkeypatch):
    """The exercise script on a scratch workspace, with the collage replaced by a tiny PNG."""
    module = load_script("daily-exercise-suggestion")
    monkeypatch.setattr(module, "WORKSPACE", tmp_path)
    monkeypatch.setattr(module, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(module, "render_collage_for_picks", lambda picks, out_path: out_path.write_bytes(PNG_BYTES))
    return module


PICKS = [{"how": "Hips & back: keep <90 degrees, don't *rush*."}, {"how": "Breathe."}]


def test_photo_script_keeps_its_request(tmp_path):
    photo = tmp_path / "exercise-2026-01-02.png"
    photo.write_bytes(PNG_BYTES)
    with fake_outbound_environment(tmp_path) as bot_api:
        assert load_script("telegram_send_photo").send_photo(photo, "<b>Done</b> &amp; dusted")
    assert bot_api.requests == [golden_photo_request("telegram-send-photo")]


def test_exercise_collage_keeps_its_request(tmp_path, exercise_job):
    with fake_outbound_environment(tmp_path) as bot_api:
        assert exercise_job.deliver_collage(PICKS, exercise_job.datetime.date(2026, 1, 2))
    assert bot_api.requests == [golden_photo_request("daily-exercise-suggestion")]


def test_exercise_collage_reaches_the_web_chat(tmp_path, exercise_job, monkeypatch):
    chat_dir = enable_webchat(tmp_path)
    monkeypatch.setattr(exercise_job, "render_collage_for_picks", lambda picks, out_path: out_path.write_bytes(make_png()))
    with fake_outbound_environment(tmp_path):
        assert exercise_job.deliver_collage(PICKS, exercise_job.datetime.date(2026, 1, 2))
    [event] = chat_events(chat_dir)
    assert event["type"] == "media" and event["meta"]["source"] == "daily-exercise-suggestion"
    assert "don't \\*rush\\*" in event["body"]


def test_exercise_reports_failure_so_the_text_fallback_runs(tmp_path, exercise_job):
    with fake_outbound_environment(tmp_path, [500]):
        assert exercise_job.deliver_collage(PICKS, exercise_job.datetime.date(2026, 1, 2)) is False


def test_video_reaches_both_surfaces(tmp_path):
    chat_dir = enable_webchat(tmp_path)
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(make_mp4())
    with fake_outbound_environment(tmp_path) as bot_api:
        assert load_script("telegram_send_video").send_video(clip, "Run a_b")
    [request] = bot_api.requests
    assert request["url"].endswith("/sendVideo")
    [event] = chat_events(chat_dir)
    assert (event["type"], event["meta"]["kind"], event["body"]) == ("media", "video", "Run a_b")
    assert event["meta"]["push"] is False


@pytest.mark.parametrize("name,send", [("telegram_send_photo", "send_photo"), ("telegram_send_video", "send_video")])
def test_a_missing_file_is_refused_before_any_send(tmp_path, name, send):
    with fake_outbound_environment(tmp_path) as bot_api, pytest.raises(FileNotFoundError):
        getattr(load_script(name), send)(tmp_path / "gone", "")
    assert bot_api.requests == []


# --- /secret ------------------------------------------------------------------------

@pytest.fixture
def secret_link_text(monkeypatch):
    monkeypatch.delenv(telegram_notice.OUTBOX_ENV_VAR, raising=False)
    return cli.build_link_message("passport-number", LINK, True, {})


def test_secret_link_keeps_its_telegram_request(tmp_path, secret_link_text):
    with fake_outbound_environment(tmp_path) as bot_api:
        assert telegram_notice.send_telegram_html(secret_link_text)
    assert bot_api.requests == [json.loads((FIXTURES / "telegram_secret_link_request.json").read_text())]


def test_secret_link_is_whole_and_sensitive_in_the_web_chat_and_nowhere_else(tmp_path, secret_link_text, capfd):
    chat_dir = enable_webchat(tmp_path)
    with fake_outbound_environment(tmp_path, [400]):
        assert telegram_notice.send_telegram_html(secret_link_text)
    [event] = chat_events(chat_dir)
    assert f"]({LINK})" in event["body"]
    assert event["meta"] == {"source": "secret-command", "push": True, "sensitive": True}
    token = LINK.rsplit("#", 1)[1]
    assert not (tmp_path / "inject").exists()
    holders = [path.name for path in tmp_path.rglob("*") if path.is_file() and token in path.read_text(errors="replace")]
    assert holders == ["events.jsonl"]
    output = capfd.readouterr()
    assert token not in output.out + output.err and "telegram failed" in output.err


def test_secret_notifier_reaches_the_web_chat(tmp_path, secret_link_text):
    chat_dir = enable_webchat(tmp_path)
    with fake_outbound_environment(tmp_path):
        assert notify.main(["stored", "passport-number"]) == 0
    assert chat_events(chat_dir)[0]["body"].endswith("Stored **passport-number** in the Keychain.")


def test_secret_send_reports_failure_when_no_surface_delivers(tmp_path, secret_link_text):
    with fake_outbound_environment(tmp_path, keychain={}):
        assert telegram_notice.send_telegram_html(secret_link_text) is False


# --- callers of deliver-output.py ----------------------------------------------------

def captured_watchdog_argv(monkeypatch):
    from health_watchdog import alerting
    calls = []
    monkeypatch.setattr(alerting, "run_with_deadline", lambda argv, deadline: calls.append((argv, deadline)))
    alerting.send_alert("disk low")
    return calls[0]


def captured_doctor_argv(home):
    from types import SimpleNamespace
    from recovery_doctor import delivery
    calls = []

    def run(argv, deadline):
        calls.append((argv, deadline))
        return SimpleNamespace(succeeded=True, stdout="")
    assert delivery.send_telegram_line(SimpleNamespace(home=home), "disk low", run=run)
    return calls[0]


@pytest.mark.parametrize("caller,source", [("watchdog", "health-watchdog"), ("doctor", "recovery-doctor")])
def test_subprocess_callers_name_themselves_and_outwait_the_sender(tmp_path, monkeypatch, caller, source):
    from lib.outbound.dispatcher import RETURN_BY_SECONDS
    argv, deadline = captured_watchdog_argv(monkeypatch) if caller == "watchdog" else captured_doctor_argv(tmp_path)
    assert deadline >= RETURN_BY_SECONDS[None] + 5
    chat_dir = enable_webchat(tmp_path)
    assert Path(argv[1]).name == "deliver-output.py"
    assert run_deliver_output(SCRIPTS / "deliver-output.py", argv[2:], tmp_path)["exit_code"] == 0
    [event] = chat_events(chat_dir)
    assert event["body"] == "disk low" and event["meta"]["source"] == source


def test_house_scan_names_itself(tmp_path, monkeypatch):
    import logging
    import subprocess
    house_scan = load_script("house_scan")
    calls = []

    def record(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    monkeypatch.setattr(house_scan.subprocess, "run", record)
    deliver_bin, log = str(SCRIPTS / "deliver-output.py"), logging.getLogger("t")
    assert house_scan.deliver_raw(deliver_bin, "x", log)
    assert house_scan.deliver_brief(deliver_bin, tmp_path / "house-scan-2026-01-02.md", log)
    assert calls == [[deliver_bin, "--source", "house-scan", "--raw", "x"],
                     [deliver_bin, "--source", "house-scan", str(tmp_path / "house-scan-2026-01-02.md")]]
