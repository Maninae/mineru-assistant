#!/usr/bin/env python3
"""Browser smoke test for the fast start (contracts #21, #22, #19 delivery state). Chromium via Playwright.

Runs a private copy of the app (app/ + lib/ copied into a temp engine root) on a
loopback port with MINERU_WEBAPP_PASSPHRASE_GATE=off and a temp chat dir; the test
itself plays the daemon by appending acks to that log. Nothing touches a real
workspace or a live service. Skipped when Playwright is not installed.

1. cold load installs the full shell cache    5. a replaced log wipes the cache, and the next open
2. offline warm open: cached history, typing     still paints from the new cache
3. spinner -> one check -> two checks -> gone; 6. one changed JS byte: new build, old cache gone
   received -> cleared drops the mark          7. /secret never gets the shell or a cache entry
4. offline send: Not sent/Retry after reload,  8. one SSE stream per open
   never auto-resent; a tap sends it once      9. chat turned off / gate switched on: cached rows go
   with its original id; its echo replaces    10. no self-reload while recording, typing or scrolled up
   the placeholder row

Run: /usr/bin/python3 -m pytest tests/frontend/test_fast_start_smoke.py -q
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

playwright_sync = pytest.importorskip("playwright.sync_api")

REPO = Path(__file__).resolve().parents[2]
SERVER_PYTHON = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
SEED_EVENTS = 120


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ScratchApp:
    """One private app instance: an engine copy, a state dir, a server process and its log."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.engine = root / "engine"
        shutil.copytree(REPO / "app", self.engine / "app", ignore=shutil.ignore_patterns("__pycache__", "qa"))
        shutil.copytree(REPO / "lib", self.engine / "lib", ignore=shutil.ignore_patterns("__pycache__"))
        self.home = root / "home"
        self.home.mkdir()
        self.state = root / "state"
        self.state.mkdir(mode=0o700)
        self.chat = self.state / "chat"
        self.port = free_port()
        self.log_path = root / "server.log"
        self.process = None
        self.gate_mode = "off"
        sys.path.insert(0, str(self.engine))
        from lib import chat_event_log   # the copy's own log helper
        self.events = chat_event_log
        self.chat.mkdir(mode=0o700)
        self.events.append_event(self.chat, "notice", "webchat", meta={"lock": "unlocked"})
        for index in range(SEED_EVENTS // 2):
            self.events.append_event(self.chat, "user_msg", "webchat", body="Seed question %d" % index,
                                     meta={"client_msg_id": "seedmsg%05d" % index})
            self.events.append_event(self.chat, "bubble_final", "daemon", body="Seed **answer** %d" % index)

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d" % self.port

    def start(self) -> None:
        env = dict(os.environ, MINERU_HOME=str(self.home), MINERU_APP_STATE_DIR=str(self.state),
                   MINERU_CHAT_DIR=str(self.chat), MINERU_WEBAPP_PORT=str(self.port), MINERU_TAILNET_HOSTNAME="",
                   MINERU_SERVE_HOSTNAMES="", MINERU_WEBAPP_PASSPHRASE_GATE=self.gate_mode,
                   PASSPHRASE_KEYCHAIN_SERVICE="scratch-nonexistent", MINERU_KEYCHAIN_ACCOUNT="scratch-nonexistent")
        log = open(self.log_path, "ab")
        # The push notifier would spawn push_send.py: stub it before main() runs.
        code = ("import sys; sys.path.insert(0, %r); import chat_push_notifier, server; "
                "chat_push_notifier.start_chat_push_notifier = lambda *a, **k: None; "
                "sys.exit(server.main(['--port', %r]))") % (str(self.engine / "app"), str(self.port))
        self.process = subprocess.Popen([SERVER_PYTHON, "-c", code], env=env, stdout=log, stderr=log,
                                        cwd=str(self.engine / "app"))
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.5):
                    return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("scratch app did not start: " + self.log_path.read_text()[-2000:])

    def stop(self) -> None:
        if self.process:
            self.process.terminate()
            self.process.wait(timeout=10)
            self.process = None

    def log_count(self, needle: str) -> int:
        return self.log_path.read_text(errors="replace").count(needle)

    def user_msgs(self, client_msg_id: str) -> int:
        return sum(1 for event in self.events.iter_log_events(self.chat / self.events.LOG_FILENAME)
                   if event["type"] == "user_msg" and (event.get("meta") or {}).get("client_msg_id") == client_msg_id)


def until(page, expression: str, timeout: float = 15.0):
    """Poll a page expression (page.evaluate, which the app's CSP allows; wait_for_function needs eval)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            value = page.evaluate("() => (" + expression + ")")
            if value:
                return value
        except Exception:
            pass
        time.sleep(0.05)
    raise AssertionError("timed out: " + expression)


CACHE_RENDERED = "performance.getEntriesByName('chat-cache-rendered').length > 0"


@pytest.fixture()
def app(tmp_path):
    scratch = ScratchApp(tmp_path)
    scratch.start()
    yield scratch
    scratch.stop()


@pytest.fixture()
def browser():
    with playwright_sync.sync_playwright() as playwright:
        launched = playwright.chromium.launch()
        yield launched
        launched.close()


def cached_event_count(page) -> int:
    return page.evaluate("""() => new Promise(resolve => {
      const req = indexedDB.open('mineru-chat');
      req.onsuccess = () => { const c = req.result.transaction('events').objectStore('events').count();
        c.onsuccess = () => resolve(c.result); };
      req.onerror = () => resolve(-1);
    })""")


def new_context(browser):
    return browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)


def cold_open(context, app):
    page = context.new_page()
    page.goto(app.url + "/#chat")
    until(page, "document.querySelectorAll('#chat-log .chat-row').length > 0")
    until(page, "navigator.serviceWorker.controller !== null")
    until(page, "caches.keys().then(k => k.length === 1)")
    return page


def test_cold_then_offline_warm_open(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    manifest_paths = page.evaluate("""async () => {
      const name = (await caches.keys())[0];
      const keys = await (await caches.open(name)).keys();
      return {name, paths: keys.map(r => new URL(r.url).pathname)};
    }""")
    build = page.evaluate("fetch('/api/feeds').then(r => r.headers.get('X-App-Build'))")
    assert manifest_paths["name"] == "mineru-shell-" + build
    assert "/" in manifest_paths["paths"] and "/static/js/chat.js" in manifest_paths["paths"]
    assert not any("lock" in p.rsplit("/", 1)[-1] or "secret" in p for p in manifest_paths["paths"])
    until(page, "indexedDB.databases().then(d => d.some(x => x.name === 'mineru-chat'))")
    page.wait_for_timeout(500)   # let the cache write land
    context.set_offline(True)
    page.reload(wait_until="commit")
    until(page, CACHE_RENDERED)
    timing = page.evaluate("performance.getEntriesByName('chat-cache-rendered')[0].startTime")
    assert timing < 1000, timing   # target 300 ms on a phone; generous here for loaded CI machines
    assert page.evaluate("document.querySelectorAll('#chat-log .chat-row').length") > 0
    page.fill("#chat-input", "typed offline")
    assert page.input_value("#chat-input") == "typed offline"
    assert page.evaluate("!document.getElementById('chat-send').disabled")
    context.close()


def test_delivery_marks_advance_with_acks(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.fill("#chat-input", "smoke delivery marks")
    page.click("#chat-send")
    until(page, "document.querySelector('.chat-ack-sending, .chat-ack-sent')")
    until(page, "document.querySelector('.chat-ack-sent')")
    client_msg_id = page.evaluate("document.querySelector('.chat-ack-sent').closest('.chat-row').dataset.clientMsgId || null")
    if not client_msg_id:
        events = list(app.events.iter_log_events(app.chat / app.events.LOG_FILENAME))
        client_msg_id = [e for e in events if e["type"] == "user_msg"][-1]["meta"]["client_msg_id"]
    app.events.append_event(app.chat, "ack", "daemon", meta={"client_msg_ids": [client_msg_id], "state": "received"})
    until(page, "document.querySelector('.chat-ack-received')")
    app.events.append_event(app.chat, "ack", "daemon", meta={"client_msg_ids": [client_msg_id], "state": "done"})
    until(page, "!document.querySelector('.chat-ack')")
    assert app.user_msgs(client_msg_id) == 1
    context.close()


def test_offline_send_is_never_resent_automatically(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.wait_for_timeout(500)
    context.set_offline(True)
    page.fill("#chat-input", "smoke offline send")
    page.click("#chat-send")
    page.wait_for_timeout(800)
    page.reload(wait_until="commit")
    until(page, CACHE_RENDERED)
    until(page, "document.querySelector('#chat-pending .chat-retry')")
    context.set_offline(False)
    page.wait_for_timeout(4000)   # a live catch-up happens; nothing may be sent on its own
    assert app.log_count("POST /api/chat/send") == 0
    record = page.evaluate("""() => new Promise(resolve => {
      const req = indexedDB.open('mineru-chat');
      req.onsuccess = () => { const all = req.result.transaction('pending').objectStore('pending').getAll();
        all.onsuccess = () => resolve(all.result); };
    })""")
    assert len(record) == 1
    original_id = record[0]["client_msg_id"]
    page.click("#chat-pending .chat-retry")
    until(page, "document.querySelector('.chat-ack-sent, .chat-ack-received') || !document.querySelector('#chat-pending .chat-row')")
    page.wait_for_timeout(1000)
    assert app.user_msgs(original_id) == 1
    assert app.log_count("POST /api/chat/send") == 1
    context.close()


def test_replaced_log_wipes_the_cache(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.wait_for_timeout(500)
    page.close()
    log_path = app.chat / app.events.LOG_FILENAME
    replacement = app.chat / "replacement.jsonl"
    replacement.write_text(json.dumps({"v": 1, "seq": 900, "ts": time.time(), "type": "bubble_final",
                                       "origin": "daemon", "body": "Only message of the new log"}) + "\n")
    os.chmod(replacement, 0o600)
    os.replace(replacement, log_path)
    page = context.new_page()
    page.goto(app.url + "/#chat")
    until(page, "document.querySelector('#chat-log').textContent.includes('Only message of the new log')")
    page.wait_for_timeout(500)
    assert page.evaluate("document.querySelector('#chat-log').textContent.includes('Seed question')") is False
    context.close()


def test_changed_js_byte_installs_a_new_build(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    old_name = page.evaluate("caches.keys().then(k => k[0])")
    page.close()
    app.stop()
    target = app.engine / "app" / "static" / "js" / "chat_banner.js"
    target.write_bytes(target.read_bytes() + b"\n")
    app.start()
    page = context.new_page()
    page.goto(app.url + "/#chat")
    until(page, "caches.keys().then(k => k.length === 1 && k[0] !== %s)" % json.dumps(old_name), timeout=20)
    until(page, "document.querySelectorAll('#chat-log .chat-row').length > 0")
    context.close()


def test_secret_never_gets_the_shell_or_a_cache_entry(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.goto(app.url + "/secret#not-a-real-token")
    page.wait_for_timeout(800)
    assert page.evaluate("!document.getElementById('chat-view')")
    paths = page.evaluate("""async () => {
      const out = [];
      for (const name of await caches.keys()) for (const r of await (await caches.open(name)).keys()) out.push(new URL(r.url).pathname);
      return out;
    }""")
    assert not any("secret" in path for path in paths)
    context.close()


def test_one_stream_per_open(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.wait_for_timeout(500)
    page.close()
    before = app.log_count("GET /api/chat/stream")
    page = context.new_page()
    page.goto(app.url + "/#chat")
    until(page, CACHE_RENDERED)
    page.wait_for_timeout(2500)   # past the old 750 ms pageshow resync
    assert app.log_count("GET /api/chat/stream") - before == 1
    context.close()


def test_ack_cleared_takes_back_received(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.fill("#chat-input", "smoke cleared mark")
    page.click("#chat-send")
    until(page, "document.querySelector('.chat-ack-sent')")
    events = list(app.events.iter_log_events(app.chat / app.events.LOG_FILENAME))
    client_msg_id = [e for e in events if e["type"] == "user_msg"][-1]["meta"]["client_msg_id"]
    app.events.append_event(app.chat, "ack", "daemon", meta={"client_msg_ids": [client_msg_id], "state": "received"})
    until(page, "document.querySelector('.chat-ack-received')")
    app.events.append_event(app.chat, "ack", "daemon", meta={"client_msg_ids": [client_msg_id], "state": "cleared"})
    until(page, "!document.querySelector('.chat-ack')")
    page.wait_for_timeout(500)
    context.set_offline(True)
    page.reload(wait_until="commit")
    until(page, CACHE_RENDERED)
    page.wait_for_timeout(300)
    assert page.evaluate("!document.querySelector('.chat-ack-received')")
    context.set_offline(False)
    app.events.append_event(app.chat, "ack", "daemon", meta={"client_msg_ids": [client_msg_id], "state": "received"})
    until(page, "document.querySelector('.chat-ack-received')")   # picked up again after an unlock
    context.close()


def test_next_open_after_a_log_reset_still_uses_the_cache(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.wait_for_timeout(500)
    page.close()
    log_path = app.chat / app.events.LOG_FILENAME
    replacement = app.chat / "replacement.jsonl"
    replacement.write_text(json.dumps({"v": 1, "seq": 900, "ts": time.time(), "type": "bubble_final",
                                       "origin": "daemon", "body": "Fresh log after compaction"}) + "\n")
    os.chmod(replacement, 0o600)
    os.replace(replacement, log_path)
    page = context.new_page()
    page.goto(app.url + "/#chat")
    until(page, "document.querySelector('#chat-log').textContent.includes('Fresh log after compaction')")
    page.wait_for_timeout(800)
    context.set_offline(True)
    page.reload(wait_until="commit")
    until(page, CACHE_RENDERED)   # the reset's wipe did not leave the cache unusable
    assert page.evaluate("document.querySelector('#chat-log').textContent.includes('Fresh log after compaction')")
    context.close()


def test_echo_replaces_a_restored_placeholder_row(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.wait_for_timeout(500)
    context.set_offline(True)
    page.fill("#chat-input", "smoke restored row")
    page.click("#chat-send")
    page.wait_for_timeout(800)
    page.reload(wait_until="commit")
    until(page, CACHE_RENDERED)
    until(page, "document.querySelector('#chat-pending .chat-retry')")
    original_id = page.evaluate("""() => new Promise(resolve => {
      const req = indexedDB.open('mineru-chat');
      req.onsuccess = () => { const all = req.result.transaction('pending').objectStore('pending').getAll();
        all.onsuccess = () => resolve(all.result[0].client_msg_id); };
    })""")
    # The POST did land before the reload: its echo arrives with the server's body.
    app.events.append_event(app.chat, "user_msg", "webchat", body="smoke restored row (as logged)",
                            meta={"client_msg_id": original_id})
    context.set_offline(False)
    until(page, "document.querySelector('#chat-log').textContent.includes('smoke restored row (as logged)')")
    until(page, "!document.querySelector('#chat-pending .chat-row')")
    assert page.evaluate("document.querySelectorAll('[data-client-msg-id=%s]').length" % json.dumps(original_id)) <= 1
    context.close()


def test_chat_turned_off_clears_cached_rows(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.wait_for_timeout(500)
    page.close()
    app.stop()
    app.gate_mode = "auto"   # no Keychain hash: chat routes are the unknown-route 404
    app.start()
    page = context.new_page()
    page.goto(app.url + "/#chat")
    until(page, "!document.getElementById('chat-unavailable').hidden")
    until(page, "document.querySelectorAll('#chat-log .chat-row').length === 0")
    page.wait_for_timeout(300)
    assert cached_event_count(page) == 0
    context.close()


def test_gate_switched_on_clears_rows_and_goes_to_lock(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.wait_for_timeout(500)
    page.close()
    app.stop()
    app.gate_mode = "on"   # no hash: fails closed, every chat request 401
    app.start()
    page = context.new_page()
    page.goto(app.url + "/#chat")
    until(page, "location.pathname === '/lock'")
    page.wait_for_timeout(300)
    assert cached_event_count(page) == 0
    context.close()


def test_no_self_reload_while_busy(app, browser):
    context = new_context(browser)
    page = cold_open(context, app)
    page.wait_for_timeout(300)
    assert page.evaluate("window.MineruChat.isIdleForReload()")
    page.focus("#chat-input")
    assert not page.evaluate("window.MineruChat.isIdleForReload()")   # keyboard up
    page.evaluate("document.activeElement.blur()")
    page.evaluate("document.getElementById('chat-scroll').scrollTop = 0")
    page.wait_for_timeout(200)
    assert not page.evaluate("window.MineruChat.isIdleForReload()")   # reading older messages
    page.evaluate("const s = document.getElementById('chat-scroll'); s.scrollTop = s.scrollHeight")
    page.wait_for_timeout(200)
    assert page.evaluate("window.MineruChat.isIdleForReload()")
    context.close()


def test_no_self_reload_while_recording(app, tmp_path):
    with playwright_sync.sync_playwright() as playwright:
        launched = playwright.chromium.launch(args=["--use-fake-ui-for-media-stream",
                                                    "--use-fake-device-for-media-stream"])
        context = launched.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True,
                                       permissions=["microphone"])
        page = cold_open(context, app)
        page.wait_for_timeout(300)
        if page.evaluate("document.getElementById('chat-mic').hidden"):
            pytest.skip("voice notes not offered in this Chromium")
        page.click("#chat-mic")
        until(page, "!document.getElementById('chat-voice-bar').hidden")
        assert not page.evaluate("window.MineruChat.isIdleForReload()")
        page.click("#chat-voice-cancel")
        until(page, "document.getElementById('chat-voice-bar').hidden")
        assert page.evaluate("window.MineruChat.isIdleForReload()")
        context.close()
        launched.close()


def warm_reopen_and_tick(app, page, marker_text: str):
    """Reload from the cache, let every idle older chunk land, then force one stream batch (refreshTurnUi)."""
    page.reload(wait_until="commit")
    until(page, CACHE_RENDERED)
    page.wait_for_timeout(2500)   # idle chunks of the older cached part (requestIdleCallback timeout 500 ms each)
    app.events.append_event(app.chat, "delivery", "daemon", body=marker_text)
    until(page, "document.querySelector('#chat-log').textContent.includes(%r)" % marker_text)
    page.wait_for_timeout(300)


def test_ended_long_turn_across_the_paint_split_stays_ended(app, browser):
    # More events than the first paint holds, so turn_start lands in an older idle chunk.
    app.events.append_event(app.chat, "turn_start", "daemon", turn_id="turnLongX")
    for index in range(100):
        app.events.append_event(app.chat, "status", "daemon", turn_id="turnLongX",
                                meta={"lines": [{"kind": "tool", "label": "Bash", "code": "step %d" % index}]})
    app.events.append_event(app.chat, "bubble_final", "daemon", body="Done with the long turn", turn_id="turnLongX")
    app.events.append_event(app.chat, "turn_end", "daemon", turn_id="turnLongX")
    context = new_context(browser)
    page = cold_open(context, app)
    until(page, "document.querySelector('#chat-log').textContent.includes('Done with the long turn')")
    assert page.evaluate("document.getElementById('chat-header-typing').hidden")
    page.wait_for_timeout(500)   # let the cache write land
    warm_reopen_and_tick(app, page, "tick after the long turn")
    assert page.evaluate("document.querySelector('#chat-log').textContent.includes('step 0')")
    assert page.evaluate("document.getElementById('chat-header-typing').hidden")
    assert page.evaluate("!document.getElementById('chat-send').classList.contains('stop')")
    assert page.evaluate("!document.querySelector('.chat-status-group.live, .chat-status.live')")
    context.close()


def owner_row_js(text: str) -> str:
    return ("[...document.querySelectorAll('#chat-log .chat-row.owner')]"
            ".find(r => r.textContent.includes(%r))" % text)


def test_older_markers_and_acks_never_override_newer_ones(app, browser):
    # Both owner messages and their first states sit in the older idle-rendered part; the newer state is
    # in the first paint. The cache render must end on the newer state, like the server render does.
    app.events.append_event(app.chat, "user_msg", "webchat", body="Old message later delivered",
                            meta={"client_msg_id": "olddeliv0001"})
    app.events.append_event(app.chat, "notice", "daemon", meta={"undelivered": "olddeliv0001"})
    app.events.append_event(app.chat, "user_msg", "webchat", body="Old message later received",
                            meta={"client_msg_id": "oldrecvd0001"})
    app.events.append_event(app.chat, "ack", "daemon", meta={"client_msg_ids": ["oldrecvd0001"], "state": "cleared"})
    for index in range(100):
        app.events.append_event(app.chat, "bubble_final", "daemon", body="Filler answer %d" % index)
    app.events.append_event(app.chat, "notice", "daemon", meta={"delivered": "olddeliv0001"})
    app.events.append_event(app.chat, "ack", "daemon", meta={"client_msg_ids": ["oldrecvd0001"], "state": "received"})
    context = new_context(browser)
    page = cold_open(context, app)
    until(page, "document.querySelector('#chat-log').textContent.includes('Filler answer 99')")
    delivered_row = owner_row_js("Old message later delivered")
    received_row = owner_row_js("Old message later received")
    assert page.evaluate("!(%s).querySelector('.chat-retry')" % delivered_row)
    assert page.evaluate("!!(%s).querySelector('.chat-ack-received')" % received_row)
    page.wait_for_timeout(500)
    warm_reopen_and_tick(app, page, "tick after the markers")
    assert page.evaluate("!(%s).querySelector('.chat-retry')" % delivered_row)
    assert page.evaluate("!!(%s).querySelector('.chat-ack-received')" % received_row)
    context.close()
