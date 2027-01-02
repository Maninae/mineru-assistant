"""`lib.outbound.deliver`: surfaces are independent, bounded in time, and judged together."""

import json
import threading
import time

import pytest

from lib.outbound import OutboundMessage, OutcomeStatus, deliver, dispatcher, registry
from lib.outbound.surface import SurfaceFailed, SurfaceUnavailable
from outbound_fakes import ScriptedSurface, fake_outbound_environment, scripted_surfaces

SECRET_TEXT = "the secret words"
MESSAGE = OutboundMessage.from_text(SECRET_TEXT, source="job")


def ok(message, context):
    return None


def raising(error):
    def behavior(message, context):
        raise error
    return behavior


def write_config(home, config):
    (home / "config").mkdir(exist_ok=True)
    (home / "config" / "outbound.json").write_text(config if isinstance(config, str) else json.dumps(config))


def test_first_surface_runs_first_and_the_second_learns_it_pinged(tmp_path):
    telegram, webchat = ScriptedSurface(ok, pings=True), ScriptedSurface(ok)
    with scripted_surfaces(telegram=telegram, webchat=webchat):
        result = deliver(MESSAGE, tmp_path)
    assert result.succeeded and result.delivered_surfaces == ["telegram", "webchat"]
    assert telegram.contexts[0].already_pinged is False and webchat.contexts[0].already_pinged is True


@pytest.mark.parametrize("error,status,printed", [
    (SurfaceFailed("HTTP 500"), OutcomeStatus.FAILED, "outbound: telegram failed: HTTP 500"),
    (SurfaceUnavailable("no token"), OutcomeStatus.UNAVAILABLE, "outbound: telegram unavailable: no token"),
    (SystemExit(1), OutcomeStatus.FAILED, "outbound: telegram failed: SystemExit"),
    (RuntimeError(SECRET_TEXT), OutcomeStatus.FAILED, "outbound: telegram failed: RuntimeError"),
])
def test_one_broken_surface_never_stops_the_other(tmp_path, capsys, error, status, printed):
    webchat = ScriptedSurface(ok)
    with scripted_surfaces(telegram=ScriptedSurface(raising(error), pings=True), webchat=webchat):
        result = deliver(MESSAGE, tmp_path)
    assert result.succeeded and result.status_of("telegram") is status
    assert webchat.contexts[0].already_pinged is False
    stderr = capsys.readouterr().err
    assert stderr.strip().splitlines() == [printed] and SECRET_TEXT not in stderr


def test_an_adapter_that_cannot_be_imported_does_not_stop_the_other(tmp_path, monkeypatch, capsys):
    webchat = ScriptedSurface(ok)
    monkeypatch.setitem(registry.SURFACE_LOCATIONS, "telegram",
                        registry.SurfaceLocation("Telegram", "lib.outbound.no_such_module", "X"))
    monkeypatch.setattr(dispatcher, "load_surface",
                        lambda name: webchat if name == "webchat" else registry.load_surface(name))
    assert deliver(MESSAGE, tmp_path).delivered_surfaces == ["webchat"]
    assert "telegram failed: ModuleNotFoundError" in capsys.readouterr().err


def test_a_hung_surface_is_left_behind_once_another_delivered(tmp_path, monkeypatch, capsys):
    release = threading.Event()
    hung = ScriptedSurface(lambda message, context: release.wait(30), pings=True, first_wait=0.1, hard_limit=30)
    webchat = ScriptedSurface(ok)
    monkeypatch.setitem(dispatcher.RETURN_BY_SECONDS, None, 0.4)
    started = time.monotonic()
    with scripted_surfaces(telegram=hung, webchat=webchat):
        result = deliver(MESSAGE, tmp_path)
    release.set()
    assert time.monotonic() - started < 3
    assert result.delivered_surfaces == ["webchat"] and result.status_of("telegram") is OutcomeStatus.FAILED
    assert webchat.contexts[0].already_pinged is False
    assert "telegram failed: no answer after" in capsys.readouterr().err


def test_a_slow_surface_keeps_its_time_when_nothing_else_delivered(tmp_path, monkeypatch):
    slow = ScriptedSurface(lambda message, context: time.sleep(0.6), first_wait=0.1, hard_limit=10)
    monkeypatch.setitem(dispatcher.RETURN_BY_SECONDS, None, 0.2)
    with scripted_surfaces(telegram=slow, webchat=ScriptedSurface(raising(SurfaceFailed("x")))):
        assert deliver(MESSAGE, tmp_path).delivered_surfaces == ["telegram"]


def test_text_sends_return_inside_the_callers_sixty_second_deadline():
    assert dispatcher.RETURN_BY_SECONDS[None] <= 50
    waits = [registry.load_surface(name).first_wait_seconds(MESSAGE) for name in registry.surface_names()]
    assert sum(waits) <= dispatcher.RETURN_BY_SECONDS[None]


def test_an_off_surface_is_never_tried_even_as_a_fallback(tmp_path, capsys):
    write_config(tmp_path, {"surfaces": {"webchat": False}})
    webchat = ScriptedSurface(ok)
    with scripted_surfaces(telegram=ScriptedSurface(raising(SurfaceFailed("HTTP 500"))), webchat=webchat):
        result = deliver(MESSAGE, tmp_path)
    assert not result.succeeded and webchat.contexts == []
    assert result.status_of("webchat") is OutcomeStatus.OFF
    assert "no surface delivered it" in capsys.readouterr().err


def test_everything_off_fails_with_a_clear_line(tmp_path, capsys):
    write_config(tmp_path, {"surfaces": {"telegram": False, "webchat": False}})
    with scripted_surfaces(telegram=ScriptedSurface(ok), webchat=ScriptedSurface(ok)):
        assert not deliver(MESSAGE, tmp_path).succeeded
    assert "every surface is turned off" in capsys.readouterr().err


def test_the_config_is_read_on_every_send(tmp_path):
    telegram, webchat = ScriptedSurface(ok), ScriptedSurface(ok)
    with scripted_surfaces(telegram=telegram, webchat=webchat):
        deliver(MESSAGE, tmp_path)
        write_config(tmp_path, {"sources": {"job": {"telegram": False}}})
        deliver(MESSAGE, tmp_path)
    assert (len(telegram.contexts), len(webchat.contexts)) == (1, 2)


@pytest.mark.parametrize("config", ["{not json", "[]", '{"surfaces": {"telegram": "no"}}', '{"surface": {}}',
                                    '{"sources": []}', '{"sources": {"job": false}}', "[" * 100000])
def test_an_invalid_config_is_loud_and_loses_nothing(tmp_path, capsys, config):
    write_config(tmp_path, config)
    with scripted_surfaces(telegram=ScriptedSurface(ok), webchat=ScriptedSurface(ok)):
        assert len(deliver(MESSAGE, tmp_path).delivered_surfaces) == 2
    assert "WARNING: config/outbound.json ignored" in capsys.readouterr().err


def test_a_dangling_config_link_is_loud(tmp_path, capsys):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "outbound.json").symlink_to(tmp_path / "gone.json")
    with scripted_surfaces(telegram=ScriptedSurface(ok), webchat=ScriptedSurface(ok)):
        assert deliver(MESSAGE, tmp_path).succeeded
    assert "broken link" in capsys.readouterr().err


def test_an_unknown_surface_name_keeps_the_other_switches(tmp_path, capsys):
    write_config(tmp_path, {"surfaces": {"telegram": False, "pager": True}})
    with scripted_surfaces(telegram=ScriptedSurface(ok), webchat=ScriptedSurface(ok)):
        assert deliver(MESSAGE, tmp_path).delivered_surfaces == ["webchat"]
    assert "unknown surface 'pager'" in capsys.readouterr().err


def test_telegram_errors_never_print_text_or_token(tmp_path, capsys):
    with fake_outbound_environment(tmp_path, statuses=[400]):
        assert not deliver(MESSAGE).succeeded
    stderr = capsys.readouterr().err
    assert "telegram failed: sendMessage HTTP 400" in stderr
    assert SECRET_TEXT not in stderr and "TESTTOKEN" not in stderr


@pytest.mark.parametrize("keychain,status", [
    ({}, OutcomeStatus.UNAVAILABLE),
    ({"telegram-bot-token": "T", "telegram-chat-id": "1"}, OutcomeStatus.FAILED),
    ({"telegram-bot-token": "T", "telegram-chat-id": "1", "telegram-allowed-chat-ids": "2"}, OutcomeStatus.FAILED),
])
def test_telegram_is_fail_closed(tmp_path, keychain, status):
    with fake_outbound_environment(tmp_path, keychain=keychain) as bot_api:
        assert deliver(MESSAGE).status_of("telegram") is status
    assert bot_api.requests == []


def test_message_validation_and_repr():
    assert SECRET_TEXT not in repr(MESSAGE)
    for bad in ({"source": "", "text": "x"}, {"source": "s"}, {"source": "s", "media_path": "x"}):
        with pytest.raises(ValueError):
            OutboundMessage(**bad)


def test_a_config_link_into_a_locked_folder_is_loud_and_loses_nothing(tmp_path, capsys):
    locked = tmp_path / "profile"
    locked.mkdir()
    (locked / "outbound.json").write_text("{}")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "outbound.json").symlink_to(locked / "outbound.json")
    locked.chmod(0)
    try:
        with scripted_surfaces(telegram=ScriptedSurface(ok), webchat=ScriptedSurface(ok)):
            assert len(deliver(MESSAGE, tmp_path).delivered_surfaces) == 2
    finally:
        locked.chmod(0o700)
    assert "WARNING: config/outbound.json ignored" in capsys.readouterr().err


def test_an_unexpected_config_error_loses_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(dispatcher, "read_routing", lambda workspace: (_ for _ in ()).throw(RuntimeError("x")))
    with scripted_surfaces(telegram=ScriptedSurface(ok), webchat=ScriptedSurface(ok)):
        assert deliver(MESSAGE, tmp_path).succeeded
    assert "every surface is ON: RuntimeError" in capsys.readouterr().err
